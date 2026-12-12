# Edge cases: what is strange on the server, in the network and on the machine

This page lists the odd, rare and racy cases the tool has met or reasoned about, so that every release and every new design can be tested against the same list. It is a test plan, not a promise: [LIMITATIONS.md](LIMITATIONS.md) says what a user may rely on, [DESIGN.md](DESIGN.md) says why the code is shaped as it is.

**How to use it.** Before changing the helper, the lock, the pack handling, the Git LFS agent or the snapshot payload, read the rows of that area. Each row says what happens and where it is tested. A change that makes a **LIMIT** row go away should turn its test around, not delete it. A new design should add a row for every new case it creates.

**Classes.**

| Class | Meaning |
|---|---|
| **SERVER** | How Seafile behaves, measured on CE or Pro 13.0 (not assumed). The tool is built on these; the test stub copies them. If a Seafile update changes one, a design that relies on it is wrong. |
| **GUARD** | A case the tool handles on purpose; a test pins the handling. |
| **FIXED** | A bug that was real once. The test keeps it fixed. |
| **LIMIT** | A known way to lose or confuse something that the tool does not prevent. Listed in LIMITATIONS.md. A test pins today's behaviour so a better design shows up as a changed test. |
| **ENV** | The machine, the file system or the language settings. |

**Where each kind of case is tested.**

| Mark | Where |
|---|---|
| `<module>::<Class>::<test>` | A unit or stub test in `tests/` (the names are checked: `tests/test_edge_cases.py` fails if a name here does not exist). |
| drill | A multi-user drill against a throwaway container (kept with the specs, `keep_probes/multi_user/`): `mu_drill.py` (six users, slow or flaky network, clocks wrong by minutes to a day), `mu_stall.py` (a push stalled past its lock), `mu_lfs.py`, `mu_real.py` (the maintainer's own server, scratch folder only). |
| probe | A single-purpose measurement against a container: `probe_cas*.py` (conditional write), `view_dirid.py`, `view_trash.py`, `probe_overwrite.py`, `doctor_repair.py`. |
| none | No test. The row says why (it cannot be reproduced on a stub, or it is a gap to close). |

---

## 1. The server (SERVER)

| ID | Case | What the server does | Tests and evidence |
|---|---|---|---|
| S1 | Upload onto a taken name with `replace=0`, or rename onto a taken name | Answers success and stores `name (1)` (a numbered copy). The rename reply is a redirect whose last segment names where the bytes landed. With several writers at once nearly all are told the same name | `test_e2e_conflict_copies::TestTheStubCopyCanNumberATakenName::test_with_the_fault_a_taken_name_is_numbered`; probe `probe_overwrite.py` (M9) |
| S2 | Upload with `replace=1` onto an existing name | Writes a new revision under the same name; two writers of the same bytes end with one file, different bytes leave a conflict copy. Not atomic in any way the client controls | probe `probe_overwrite.py` (40 of 40 safe on CE, 4 KiB); `test_upload_body_length::AgainstTheServersRuleTests::test_an_upload_the_server_stored_one_byte_too_long_is_noticed_and_sent_again` |
| S3 | `update-api?head=<library head>` (the conditional write of an existing ref) | Replaces only if the file is unchanged since that head, or was deleted since (then it is created again); otherwise the other value stays and this write is stored as `name (SFConflict ...)`. Answers 200 either way. A name absent at that head: 441; a bad head: 500; a folder at the name is kept | `test_e2e_lost_update::TestTheConditionalWrite`; `test_e2e_lost_update::TestAWriteMadeAfterTheCheckWins::test_a_write_that_lands_as_the_head_is_read_is_not_overwritten`; probe `probe_cas.py`, `probe_cas2.py` |
| S4 | Delete | Unconditional, by path. A delete of a path that is a folder removes everything in it. The server answers success for a path that is already gone | `test_helper::TestRemoteHelper::test_cmd_push_delete_branch`; see L1, L2 |
| S5 | Upload link | Expires; a chunked upload (1 GiB and over) keeps a partial file by path | `test_upload_link_refresh`, `test_upload_chunked_redirect` |
| S6 | Upload size limits | A proxy may refuse a body (413) or reset the connection above its limit; a request of about 1.75 GiB is accepted and 2 GiB is reset on the maintainer's server | `test_pack_split::TestSizeRefusal::test_a_413_is_a_refusal_whatever_the_size`; `test_pack_split::TestSplitOnRefusal::test_a_refused_pack_is_rebuilt_smaller_until_the_server_takes_it` |
| S7 | Names | Stored in NFC; a double quote becomes `%22`; a name over 255 UTF-8 bytes is refused; case is kept | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_view_reports_two_names_that_collapse_to_one`; `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_view_name_too_long_for_its_marker_is_refused` |
| S8 | Listings | Complete to at least 5,100 entries (paging parameters are ignored); a listed `mtime` is the server's clock; a folder entry carries an `id` that changes with anything inside it; a file entry carries its content id | `test_e2e::TestStubRealismAndRefFault::test_stub_listing_includes_mtime_and_size`; probe `view_dirid.py` |
| S9 | A file the listing shows but the download answers 404 or empty for | Happens (a file host that cannot serve one file); "cannot tell" must never be read as "absent" | `test_client::TestAStateFileTheFolderListsIsNeverAbsent`; `test_e2e::TestAListedRefThatCannotBeReadIsNotOverwritten` |
| S10 | A listing that answers 404 for a folder that exists, or a 5xx | Transient; must stop the caller, never read as an empty or absent folder | `test_helper::TestAnAbsentLookingRefWhoseFolderCannotBeListed::test_a_listing_that_fails_twice_refuses_the_update`; `test_e2e_listing_faults` |
| S11 | `Date` header | Gives the server's time; without it the client falls back to its own clock and says so once | `test_client::TestClientFailsLoudly::test_get_server_time_warns_once_when_it_uses_the_local_clock`; `test_client::TestStreamingTransfers::test_server_time_offset_from_date_header` |
| S12 | Rate limit | The server answers 429 above about 3,000 requests a minute per account; a push makes 100 to 250 requests | `test_client_retry_cap::TestARenameIsSentAgainAfterAThrottle::test_a_server_that_keeps_throttling_is_a_refusal_after_four_tries`; the limit itself was not reached in any drill (7 users on the maintainer's server) |
| S13 | Quota and size | A server-side copy adds no blocks, but the quota and the library size count each copy at its full size; deleting frees quota at once and disk only after history expires and GC runs | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_view_says_the_quota_counts_each_copy_at_full_size` |
| S14 | History and trash | With history on, a deleted folder is in the trash and `PUT /api2/repos/<id>/dir/revert/` with the trash's `commit_id` restores it; with history off it is gone | probe `view_trash.py`; LIMITATIONS "Library history" |
| S15 | Folder permissions on Pro | A folder the account may not see is not listed; a recursive delete of its parent still removes its contents | `test_e2e_prune::PruneLimitTests::test_an_account_that_may_not_see_every_folder_is_refused_with_no_override`; `test_helper::PruneEmptyRefParentsTests::test_an_account_that_may_not_see_every_ref_deletes_no_folder`; real-server `test_realserver::SharedUserTests` |
| S16 | Library deleted, moved or renamed in the web UI | Looks like an empty remote (404); a fetch with `--prune` would delete every tracking branch | `test_e2e::TestAVanishedRepositoryIsRecognisedWhateverTheRefspec`; `test_git_util::AdvertisedRecordTests` |
| S17 | Desktop sync of the remote's library, or edits in the web UI | Not supported: sync clients rewrite names and mtimes, the web UI can delete or restore files | LIMITATIONS "Supported setups"; none (cannot be reproduced on the stub) |
| S18 | A web restore or trash revert onto a name that is taken | The reverted file replaces the newer one there (a newer branch value leaves the listing); a folder comes back as `name (1)` (from the source, untried) | none (measured on CE and Pro, review of the prune design) |
| S19 | A folder creation and an upload of one name at once | The file takes the name and the folder is renamed `name (1)` or `(SFConflict ...)`; what is inside goes out of git's view and is not deleted | none (measured, 200 trials, review 48) |

## 2. Refs and pushes

> **0.12:** this section describes the released 0.10 line (repository format 1: ref files, a lock, the old compaction). 0.12 writes only format 2, where there are no ref files and no lock, so these rows are closed there by construction (section 11 says which) and the tests they name live on the 0.10 line, not on this branch (`tests/edge_cases_not_ported.txt`).


| ID | Case | What happens | Class | Tests and evidence |
|---|---|---|---|---|
| R1 | Two pushes of one branch at once | The lock queues them; the second is refused `fetch first` if the branch moved | GUARD | `test_e2e_lost_update`; drill `mu_drill.py` (0 violations, only `fetch first`) |
| R2 | A write that lands after the check | The conditional write keeps the other value and stores ours as a conflict copy; the read-back sees the other value and refuses | GUARD | `test_e2e_lost_update::TestAWriteMadeAfterTheCheckWins`; `test_helper::TestPushRefReadBack::test_a_conflict_copy_beside_the_ref_is_reported_not_swallowed` |
| R3 | A conflict copy or numbered copy beside a ref | Ignored by fetch and `ls-remote` with a warning that names it; never read as a ref; gc and prune refuse or skip as designed | GUARD | `test_refs::TestConflictCopies::test_listing_skips_a_conflict_copy_with_a_specific_message`; `test_e2e_ref_folder::TestAPushNeverReplacesAFolderOfRefs::test_a_numbered_copy_of_a_ref_does_not_stop_gc_or_the_listing`; `test_e2e_prune::PruneRefusalTests::test_a_numbered_copy_of_a_ref_stops_it` |
| R4 | A new branch or tag sent twice (a retrying proxy) | The second leaves `name (1)`; ignored with a warning | LIMIT | `test_e2e_conflict_copies::TestTheStubCopyCanNumberATakenName::test_with_the_fault_a_taken_name_is_numbered` |
| R5 | A ref write whose reply is lost | One short attempt, never resent. The ref is read once: if it holds the pushed commit the push succeeds with a note, otherwise the error says what the ref held | FIXED (0.10.17) | `test_helper::TestRemoteHelper::test_a_ref_write_whose_reply_was_lost_but_which_landed_is_a_success`; `test_helper::TestRemoteHelper::test_a_failed_ref_write_says_what_the_ref_holds_when_it_is_not_this_pushs`; `test_e2e_failed_nested_push::TestAFailedNestedPushLeavesNoFolderBehind::test_a_write_that_landed_but_was_not_answered_keeps_its_folder_and_ref`; drill flaky network |
| R6 | A stale-head update whose reply is lost | The server kept the other value; the error names the conflict copy | FIXED (0.10.17) | `test_helper::TestRemoteHelper::test_a_failed_update_that_lost_to_another_value_names_the_conflict_copy` |
| R7 | A failed push of `a/b/c` | The empty folders it made are removed, deepest first, only while empty and only while the push holds its lease | GUARD | `test_e2e_failed_nested_push::TestAFailedNestedPushLeavesNoFolderBehind::test_the_folder_a_failed_ref_write_made_is_removed` |
| R8 | A branch named like a folder (`a` beside `a/b`) | Refused after asking the server; a folder that appears between the question and the write is not replaced by a new branch | GUARD | `test_e2e_ref_folder::TestAPushNeverReplacesAFolderOfRefs::test_a_branch_named_like_a_folder_is_refused`; `...::test_a_folder_that_appears_after_the_check_is_not_replaced_by_a_new_branch`; `...::test_a_branch_below_a_branch_is_refused_and_the_remote_stays_readable` |
| R9 | An update of an existing branch while a folder appears there | Would replace the folder (the server replaces a folder with `replace=1`); needs the branch deleted and `a/...` created under the lock, by an old client or the web UI | LIMIT | none (needs a second writer that ignores the lock) |
| R10 | A ref listed but unreadable | Never overwritten or deleted; named in the error | GUARD | `test_e2e::TestAListedRefThatCannotBeReadIsNotOverwritten` (3 tests); `test_e2e_unreadable_advertised_ref` |
| R11 | Late or repeated update of a branch that was deleted meanwhile | The conditional write creates it again, because the server treats "deleted since" as "unchanged": the deleted branch comes back | LIMIT | `test_edge_cases::EdgeCaseTests::test_a_late_conditional_update_brings_back_a_branch_deleted_since`; drill `mu_stall.py` ("LOSS REPRODUCED: delete-then-late-write", with and without skewed clocks) |
| R12 | Late or repeated delete of a branch pushed again under that name | The delete is unconditional and removes the newer branch; the pusher's commits stay in its clone | LIMIT | `test_edge_cases::EdgeCaseTests::test_a_late_delete_removes_a_branch_pushed_again_under_that_name`; probe (a deletion marker was tried and rejected: it breaks existing versions) |
| R13 | A machine that sleeps in the middle of a push | An update of a branch that changed is refused (conflict copy); it can bring back a deleted branch or carry out its own pending delete | LIMIT | `test_lock::TestAFailedQueueScanStillReadsTheOwnTicket::test_a_suspend_the_monotonic_clock_slept_through_still_lapses_the_lease`; drill `mu_stall.py` |
| R14 | Deleting the last branch under a folder (`feature/x`) | Also removes the folder; a repeated request can remove a branch created there since | LIMIT | `test_helper::PruneEmptyRefParentsTests::test_the_owner_still_prunes_what_its_own_delete_emptied` |
| R15 | `git push :refs/heads/` | Refused (would delete every branch) | GUARD | `test_helper::TestRemoteHelper::test_cmd_push_delete_branch` |
| R16 | A remote that is empty because it was removed | `list` fails and names `git remote set-url`; a push warns | GUARD | `test_e2e::TestAVanishedRepositoryIsRecognisedWhateverTheRefspec`; `test_git_util::AdvertisedRecordTests` |
| R17 | Two object formats (SHA-1 and SHA-256) | A push into a remote holding packs of both is refused; a remote with no refs left keeps its format | GUARD | `test_helper::TestRemoteHelper::test_a_remote_holding_packs_of_both_formats_refuses_a_push`; `test_e2e::TestPushFetchRoundTrip::test_a_remote_with_no_refs_left_keeps_its_object_format` |
| R18 | A library restored to an older state | Branches go back with it; a clone that has the newer commits can push them again | LIMIT | `test_edge_cases::EdgeCaseTests::test_a_remote_restored_to_an_older_state_takes_a_newer_clone_back` |
| R19 | Clients older than 0.10.13 on one repository | They overwrite a branch without the condition and can undo another's push after a stall | LIMIT | none (an old client cannot be run here); UPGRADING |
| R20 | A caching proxy in front of the API | Not supported: an old answer can let an update replace a newer one or two clients hold the lock | LIMIT | none (S17) |
| R21 | Git 2.34 to 2.36 send `option object-format` with no value | Answered `ok`; any other answer makes git exit 128 without a word | FIXED (0.10.20) | `test_helper::TestRemoteHelper::test_object_format_negotiation` |
| R22 | A `--force-with-lease` value git has quoted (a non-ASCII name, `core.quotePath` on) | Unquoted and enforced. Git ignores the reply to this option, so a value that cannot be read refuses the push | FIXED (0.10.20) | `test_helper::TestRemoteHelper::test_a_quoted_cas_value_is_read`; `test_helper::TestRemoteHelper::test_a_push_after_an_unreadable_lease_is_refused`; `test_e2e::TestLeaseOptionsAsGitSendsThem::test_force_with_lease_on_a_non_ascii_branch` |
| R23 | Somebody pushes to a branch while another machine's delete of it waits for the lock | Refused: the ref is not what that push listed | GUARD | `test_edge_cases::EdgeCaseTests::test_a_delete_of_a_branch_that_moved_since_it_was_listed_is_refused` |
| R24 | `--force-with-lease` of a branch this clone has no tracking ref of | Git says "must not exist" with an all-zero id; read as such, so a new branch is published | FIXED (0.10.20) | `test_helper::TestRemoteHelper::test_an_all_zero_lease_means_the_ref_must_not_exist`; `test_e2e::TestLeaseOptionsAsGitSendsThem::test_force_with_lease_publishes_a_new_branch` |
| R25 | A clone made with `--filter` sends the filter again on every fetch | The note that it is ignored says which config line to unset | GUARD | `test_quiet_failures::FailuresThatUsedToBeSilentTests::test_the_filter_note_says_how_to_stop_it_repeating` |
| R26 | `--depth`, `--filter` and other requests the helper cannot honour (git drops the `unsupported` reply silently) | A note says what was ignored | FIXED (0.10.20) | `test_quiet_failures::FailuresThatUsedToBeSilentTests::test_a_shallow_or_partial_clone_request_is_reported_once` |
| R27 | A client of v0.10.8 or older pushes `feature` where `feature/...` branches exist | The whole folder of branches is replaced by one file and the push reports success | LIMIT | none (an old client cannot be run here); LIMITATIONS says such clients are not supported |
| R28 | A branch moved away and back while an update was stalled | The update applies: the server's condition is on the content, not on the history | LIMIT | none (measured, review 48) |
| R29 | An empty folder left under `refs/heads` (a Pro non-owner deleting the last branch, a failed push that lost its lock, or by hand) | Every fetch and `ls-remote` stops with "twice answered empty" until the owner removes it or a branch is pushed there | LIMIT | `test_refs::TestEmptyListingOfAKnownDirectory::test_strict_listing_treats_it_as_a_read_failure` |
| R30 | A push of several refs | Not atomic: some can land and others fail. `--atomic` is refused | LIMIT | none (there is no multi-ref write) |

## 3. The lock

> **0.12:** this section describes the released 0.10 line (repository format 1: ref files, a lock, the old compaction). 0.12 writes only format 2, where there are no ref files and no lock, so these rows are closed there by construction (section 11 says which) and the tests they name live on the 0.10 line, not on this branch (`tests/edge_cases_not_ported.txt`).


| ID | Case | What happens | Class | Tests and evidence |
|---|---|---|---|---|
| L1 | Two clients ask at the same moment | A short settlement window; a peer that started later does not take the lock | GUARD | `test_lock::TestLockSettlementWindow::test_a_peer_that_started_later_does_not_take_the_lock` |
| L2 | A holder dies or is slow | The lease lapses and the ticket is reaped; a holder's renewal counts as progress for waiters | GUARD | `test_lock::TestWaitingIsBoundedByProgressNotByTheClockAlone::test_a_queue_that_keeps_moving_outlasts_the_flat_timeout` |
| L3 | A suspended machine | The monotonic clock stops in a suspend; the wall clock still lapses the lease | GUARD | `test_lock::TestAFailedQueueScanStillReadsTheOwnTicket::test_a_suspend_the_monotonic_clock_slept_through_still_lapses_the_lease` |
| L4 | A client clock wrong by minutes to a day | Ordering uses the server's `Date`; no lock is wrongly stale, nothing pushed is lost | GUARD | `test_lock::TestConcurrencyAndLocking::test_a_stalled_wall_clock_still_yields_to_a_ticket_already_on_the_remote`; drill `mu_drill.py --skew 0,300,-300,86400,-3600,45` (0 violations) and `mu_stall.py` with `MU_SKEW_A`/`MU_SKEW_B` |
| L5 | A conflict copy of a ticket | Holds the lock for one lease, then is reaped | GUARD | `test_lock::TestConcurrencyAndLocking::test_a_conflict_copy_of_a_released_holders_ticket_holds_the_lock_for_one_lease` |
| L6 | A ticket that is listed but cannot be read | Every strict scan fails closed and every push is refused; the message names the file and `unlock --force <url>`. Ignoring it by age was reviewed and rejected (an uncapped lease, a client clock that stands in for the server's) | GUARD | `test_lock::TestConcurrencyAndLocking::test_an_unreadable_ticket_stops_the_fence_and_the_message_names_the_file_and_the_fix`; `test_lock::TestConcurrencyAndLocking::test_corrupt_ticket_payload_is_skipped` |
| L7 | An expired ticket nobody reaped | Not brought back over a live peer | GUARD | `test_lock::TestConcurrencyAndLocking::test_an_expired_unreaped_ticket_is_not_resurrected_over_a_live_peer` |
| L8 | `unlock --force` | Watches the queue for one lease and refuses if it is renewed; a push stalled that long still looks abandoned | LIMIT | `test_lock::TestConcurrencyAndLocking::test_force_unlock_reports_a_partial_sweep` |
| L9 | A push stalled past its lock while another pushes | The late write is refused for an existing branch that changed; see R11 for a deleted one | GUARD / LIMIT | drill `mu_stall.py` (update and create: no loss) |
| L10 | No `Date` header | The local clock is used and said once; the lock stays usable, but another client's ticket that only *looks* expired on that clock is left in place (a note says so; `unlock --force <url>` removes it) | GUARD | `test_client::TestClientFailsLoudly::test_get_server_time_warns_once_when_it_uses_the_local_clock`; `test_lock::TestConcurrencyAndLocking::test_without_the_servers_time_an_expired_looking_ticket_is_not_removed` |
| L11 | A writer whose server replies carry no `Date` header | It stamps its ticket with its own clock; a reader with the server's time can judge a live ticket of a slow clock expired | LIMIT | none (needs a proxy that strips `Date` for one machine only) |

## 4. Packs, gc and prune

> **0.12:** this section describes the released 0.10 line (repository format 1: ref files, a lock, the old compaction). 0.12 writes only format 2, where there are no ref files and no lock, so these rows are closed there by construction (section 11 says which) and the tests they name live on the 0.10 line, not on this branch (`tests/edge_cases_not_ported.txt`).


| ID | Case | What happens | Class | Tests and evidence |
|---|---|---|---|---|
| G1 | A pack uploaded truncated under a 2xx | The upload is listed back at its size; a wrong size is removed (only a pack this push uploaded, or one the check showed at the wrong size, and only while the lock is held) | GUARD | `test_pack_split::TestSplitOnRefusal::test_a_name_the_remote_held_before_is_not_removed_by_a_refused_attempt` |
| G2 | The upload check cannot list | Nothing is removed; the push stops and says to run it again | GUARD | `test_pack_split` (refused attempt) |
| G3 | A pack the proxy refuses (413) | Removed, rebuilt smaller (never below 4 MiB, at most six times); the cap that worked is remembered per remote | GUARD | `test_pack_split::TestSplitOnRefusal::test_a_413_keeps_the_cap_that_worked_in_the_repository`; `test_pack_split::TestSplitOnRefusal::test_a_push_by_url_has_no_remote_to_keep_the_cap_for` |
| G4 | A stale clone re-sends a pack the remote holds | Not uploaded again | GUARD | `test_e2e_stale_clone_pack` |
| G5 | The lock is lost during gc cleanup | The remaining deletions stop and are reported; gc exits non-zero | GUARD | `test_gc::TestGcRecoveryAndFencing`; `test_gc::TestRemoteGC::test_gc_aborts_and_preserves_packs_if_lock_lost_before_cleanup` |
| G6 | `gc` never frees space | A repository does not shrink; secrets pushed once stay until `gc --prune` | LIMIT | `test_e2e_prune::PruneTests::test_a_deleted_branch_is_set_aside_by_one_run_and_dropped_by_a_later_one` |
| G7 | `gc --prune`: set aside first, drop in a later run | A restored ref is rescued whatever the age; a pack restored from the trash waits the grace period again; a failed record write deletes nothing | GUARD | `test_e2e_prune::PruneTests::test_a_restored_ref_is_rescued_by_the_next_run_whatever_the_age`; `test_e2e_prune::PruneLimitTests::test_a_pack_restored_from_the_trash_waits_the_grace_period_again`; `test_e2e_prune::PruneLimitTests::test_an_unreadable_record_is_said_and_drops_nothing` |
| G8 | A push stalled longer than the prune grace | Can lose what it needs (it is still in that clone) | LIMIT | none (needs a clock jump of the grace period) |
| G9 | Machines older than 0.10.10 running payload gc | Delete at once and can remove an object just reused | LIMIT | none (an old client) |
| G10 | The tail merge after a push | Waits at most 15 s for the lock; never fails the push | GUARD | `test_e2e_lost_update::TestTheAutomaticMergeDoesNotQueueForLong::test_it_waits_no_longer_than_before` |
| G11 | The aside folder restored together with its old record, or a v0.10.13 or 0.10.14 machine pruned in between | A pack with an old time and no later "seen" time is due on the next `gc --prune`. A restored record brings its old times back with it, so nothing in the folder shows that it was restored | LIMIT | none |
| G12 | A late or repeated delete of a pack after the same objects were pushed again (pack names come from content) | It removes the new upload; clones fail until the next prune rescues the objects from the set-aside pack | LIMIT | none (needs a very late request) |
| G13 | A pack stored damaged at exactly the right size | A push proves packs by size only, so the ref is written; clones then fail, and a later push skips the name it already sees at that size | LIMIT | none (a recorded cost decision, DESIGN section 4.5) |
| G14 | A full `gc` that read an older value of a ref than the packs it listed | Keeps every object; it used to delete the newest commit's pack | FIXED (0.10.9) | `test_gc_keeps::AnOldRefAnswer::test_the_newest_commit_survives_a_gc_that_saw_the_ref_before_it` |
| G15 | An upload error whose text contains "HTTP 413" (for example from a path) | Read as a size refusal: the packs are rebuilt smaller before the real error shows | LIMIT | none |

## 5. Git LFS

| ID | Case | What happens | Class | Tests and evidence |
|---|---|---|---|---|
| F1 | Two uploaders of one object | Each uploads under its own `.part-` name and renames; a peer that stored the same bytes first is kept (its numbered copy is left alone) | GUARD | `test_lfs::TestLFSUploadAgainstTheStub::test_a_peer_that_stored_the_same_bytes_first_is_kept_and_its_numbered_copy_is_left_alone` |
| F2 | The rename names no landing | Nothing reads the reply for a landing name any more (0.10.18): the folder is listed afterwards and only a file at the oid, at the size, counts | FIXED (0.10.18) | `test_lfs::TestLFSUploadAgainstTheStub::test_a_numbered_copy_the_rename_leaves_is_never_deleted` |
| F3 | An object of the wrong size under the oid | Replaced only by bytes that hash to the oid; a short or wrong local file replaces nothing | GUARD | `test_lfs::TestLFSUploadAgainstTheStub::test_a_short_local_object_never_replaces_a_good_remote_one`; `...::test_a_local_object_that_does_not_hash_to_the_oid_replaces_nothing` |
| F4 | A same-size damaged object on the server | Not found by the upload's size check (accepted collateral); the download hashes the content and refuses it | GUARD | `test_lfs::TestLFSTransferAgent::test_lfs_download_of_a_same_size_wrong_content_object_is_an_error` |
| F5 | A download shorter than announced, or without a size | Refused when the size is known; the hash covers the rest | GUARD | `test_lfs::TestLFSTransferAgent::test_lfs_download_flags_a_size_mismatch` |
| F6 | An empty object | Downloaded and hashed | GUARD | `test_lfs::TestLFSUploadAgainstTheStub::test_an_empty_object_is_downloaded_and_hashed` |
| F7 | The server answers 2xx for a failed upload | The upload is read back from a listing; a mismatch is an error | FIXED | `test_lfs::TestLFSUploadAgainstTheStub::test_a_rename_the_server_does_not_perform_is_an_error_and_leaves_no_part_file` |
| F8 | Our rename did not happen but a peer's identical object is there | Success; our `.part-` file is removed | FIXED (0.10.16) | `test_lfs::TestLFSUploadAgainstTheStub::test_our_part_file_is_dropped_when_a_peer_settled_the_object_and_our_rename_did_not_happen` |
| F9 | Two machines repairing one damaged object at the same moment | Both overwrite the name with the same verified bytes (one server operation each, nothing deleted or renamed); the numbered copies a rename leaves stay as litter | FIXED (0.10.18) | `test_snapshot_payload::PayloadRetentionTests::test_a_damaged_object_is_overwritten_from_a_verified_copy_and_nothing_is_deleted_or_renamed`; `test_lfs::TestLFSUploadAgainstTheStub::test_a_repair_overwrites_in_one_operation_and_renames_and_deletes_nothing`; probe `probe_overwrite.py` (M9, M10, CE only) |
| F10 | A path in the object id | Refused | GUARD | `test_lfs::TestLFSTransferAgent::test_lfs_rejects_invalid_oid_path_traversal` |
| F11 | A library name with a space | The agent URL is quoted; a split URL is refused | GUARD | `test_lfs_setup::TestLfsSetup::test_the_transfer_agent_refuses_a_url_git_lfs_split` |
| F12 | No git folder found by `lfs-transfer` | Looks at `GIT_DIR` and `./.git`; warns when none | FIXED (0.10.17) | `test_cli::TestCLISetHeadAndLFSTransfer::test_lfs_transfer_without_a_git_folder_falls_back_to_the_repository_folder_or_warns` |
| F13 | `lfs.standalonetransferagent` set by hand in a repository that has a second remote (GitHub) | Large files of a push to that remote go to Seafile, and it holds pointers it cannot resolve. `lfs-setup` refuses to set this without `--all-remotes` | LIMIT | `test_lfs_setup::TestLfsSetup::test_another_remote_stops_the_all_remotes_selector_unless_asked` |
| F14 | A proxy that answers a rename with 307 or 308 | Every Git LFS and payload upload fails, with an error; nothing is deleted | LIMIT | none |

## 6. The snapshot tool: capture, restore, payload and views

| ID | Case | What happens | Class | Tests and evidence |
|---|---|---|---|---|
| P1 | `--payload-view-replace` | Deletes only a view this version finished for the same vault, and only if the folder is exactly as built: a marker `<name>.grs-view` naming the vault and the folder's id | GUARD | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_replace_deletes_only_a_finished_view_of_this_vault`; `...::test_a_marker_proves_the_folder_it_was_written_for_and_no_other`; probe `view_dirid.py` (CE and Pro) |
| P2 | A view deleted by hand but its marker left, then the user's own folder of that name | Not deleted | GUARD | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_marker_proves_the_folder_it_was_written_for_and_no_other` |
| P3 | A marker with no folder | Removed before a new build (if it names this vault); another vault's is left and the run refused | GUARD | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_marker_without_its_folder_is_removed_before_a_new_build` |
| P4 | A view build that stops half way | No marker, so replace never removes it; the message says it may be unfinished | GUARD | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_view_that_stops_half_way_is_not_marked_and_is_not_replaced` |
| P5 | The marker cannot be deleted | Nothing is deleted | GUARD | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_replace_whose_marker_cannot_be_removed_deletes_nothing` |
| P6 | A file added to the view between the check and the delete | The id is read again just before the delete; a change stops the replace. A file added after that is removed, and is in the trash only while library history is on | GUARD / LIMIT | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_file_added_between_the_check_and_the_delete_stops_the_replace`; probe `view_trash.py` |
| P7 | Two refreshes of one view name at once | One lock for a vault's views: the second waits or stops with a message. The lease is renewed while copies are placed (the lock has no background renewal) and proven again before every delete and before the marker; a lost lock stops the run | FIXED (0.10.17) | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_view_is_built_under_the_vault_views_lock`; `...::test_the_view_lock_is_renewed_while_copies_are_placed`; `...::test_a_view_whose_lock_was_lost_changes_nothing_more` |
| P8 | A file named with the hash of another object in the same folder | Left out and reported (the copy-then-rename would move the wrong file) | FIXED (0.10.17) | `test_snapshot_payload::ViewOrderTests::test_a_name_that_is_the_hash_of_another_object_in_the_folder_is_found` |
| P9 | A file named by its own hash | Placed last in its folder | FIXED | `test_snapshot_payload::ViewOrderTests::test_a_file_named_by_its_own_hash_is_placed_after_a_copy_of_the_same_bytes` |
| P10 | View names | No edge spaces, trailing dots, control characters or `.grs-view` suffix; too long for the marker; NFC | GUARD | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_view_names_a_server_could_read_as_another_folder_are_refused`; `...::test_a_view_name_too_long_for_its_marker_is_refused` |
| P11 | Two names that are one name on the server (NFC twins) | Reported; one is left out | GUARD | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_view_reports_two_names_that_collapse_to_one` |
| P12 | An object missing from the server | The view is refused before anything is built | GUARD | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_a_view_is_refused_when_objects_are_missing` |
| P13 | A hostile manifest (a path that leaves the folder, a bad snapshot id) | Refused before any write | GUARD | `test_snapshot_payload::PayloadManifestAndSelectionTests::test_a_symlink_in_the_tree_cannot_carry_a_payload_write_outside` |
| P14 | Names Windows cannot hold, names over 255 bytes, a volume that folds names | Set aside or warned about; never silently merged | ENV | `test_snapshot_payload::PayloadManifestAndSelectionTests::test_windows_name_rules`; `test_snapshot_tool::RestoreNameLimitTests::test_a_volume_that_counts_bytes_sets_aside_a_name_over_255_of_them` |
| P15 | A deleted branch that a scheduled vault still pushes | Comes back; a keep job stops on a deleted branch | LIMIT | `test_snapshot_payload::LostRefConsentTests::test_a_keep_job_stops_on_a_deleted_branch_and_nothing_is_touched` |
| P16 | A restore drill | A good snapshot passes and its folder is removed; a damaged object fails it and keeps the folder | GUARD | `test_snapshot_runreport::RestoreDrillTests::test_a_good_snapshot_passes_and_the_directory_is_removed`; `test_snapshot_runreport::RestoreDrillTests::test_a_damaged_object_fails_the_drill_and_keeps_the_directory` |
| P17 | `--exclude /private`, meant as the top-level folder only | The leading `/` is ignored and every `private` at any depth is left out. Kept on purpose (narrowing it would start uploading what is left out today); from 0.10.21 a note names the deeper folders | LIMIT | `test_snapshot_capture::ExcludeAnchorTests::test_only_a_directory_the_tool_found_is_anchored`; `test_snapshot_capture::PortedExcludeAnchorTests::test_a_slash_pattern_that_reaches_deeper_is_said` |
| P18 | `--default-excludes` on a source that is not itself a git repository | `node_modules`, `.venv`, `__pycache__` and the like are dropped by name, hand-written files in them too. Every run lists what it left out, by folder | LIMIT | none |
| P19 | A source that mixes case-sensitive and case-folding folders (a WSL folder, Windows' per-folder flag) | A folder listing two names that differ only in case makes the vault keep names apart by case, and the run says so. Before, one file of the pair was left out with exit 0, and a 0.10.20 run on the same vault does so again | FIXED (0.10.21) | `test_snapshot_capture::PortedCasePairTests::test_both_files_of_a_pair_are_recorded_and_it_is_said`; `test_snapshot_capture::PortedCasePairTests::test_a_pair_is_found_and_reported_whatever_the_disk`; `test_snapshot_capture::PortedCasePairTests::test_a_rename_by_case_elsewhere_leaves_one_spelling` |
| P20 | Writes through a memory-mapped view on Windows (numpy memmap, SQLite, LMDB) | Size and times do not change, so the snapshot keeps the old bytes. `--payload-rehash` or `--rebuild-index` finds them | LIMIT | none (documented in PAYLOAD.md) |
| P21 | A volume with no change time (FAT, exFAT, some shares), and a same-size rewrite that keeps the old time | Trusted from the cache once older than the one-hour margin | LIMIT | `test_snapshot_payload::PayloadBasicsTests::test_a_volume_with_no_change_time_gets_the_hour_margin` |
| P22 | What a snapshot never holds: empty folders, a nested repository's own `.git`, what is behind a Windows junction, folder times | Junctions are warned about; the rest is documented | LIMIT | `test_snapshot_tool::SnapshotGuardTests::test_paths_behind_a_junction_are_left_out_and_reported` |
| P23 | A file that is always being written | The run fails with git's message and makes no snapshot | GUARD | `test_snapshot_tool::ChangedWhileReadTests::test_a_file_that_keeps_changing_fails_with_gits_message` |
| P24 | `--payload-skip-changing`, then `--payload-keep` with deletion | A file that was always skipped can lose its only stored version; the run names it and needs `--payload-accept-loss` | LIMIT | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_payload_keep_names_the_paths_whose_last_stored_version_goes` |
| P25 | Objects uploaded but not pushed for longer than the grace period (a machine offline, a very slow push, or the vault pushed with plain `git push`) | A delete run elsewhere sets them aside and later deletes them; if the file changed meanwhile that version is gone | LIMIT | none (assumption A6 in PAYLOAD.md); a design with upload claims is reviewed and waits for the maintainer |
| P26 | Two delete runs at once, a branch made and lost between two runs, or `payload/gc-seen.json` removed | The check for lost history does not fire and that history's objects can be set aside. From 0.10.21 a missing record is said | LIMIT | `test_snapshot_payload::PayloadRetentionTests::test_a_listed_fence_baseline_the_file_host_will_not_serve_is_not_a_first_run` (the case that is caught); `test_snapshot_payload::PayloadRetentionTests::test_a_missing_record_of_earlier_tips_is_said` |
| P27 | The new time stamp of a payload gc run file is answered success and not stored | Not noticed: the grace period counts from the start of the run | LIMIT | none (listed unchecked in `test_write_sites`) |
| P28 | Two machines or containers with the same host name sharing one vault | The lock also records the machine (and on Linux the container's process space); a holder from elsewhere is never taken for dead, and the message says to delete the file if it is. A reboot of an ordinary machine or of WSL clears it by itself; a container restarted after a killed run needs that once. macOS has no such id, so there the host name still decides | FIXED (0.10.21) | `test_snapshot_tool::StaleLockTests::test_a_lock_from_another_machine_with_this_host_name_is_not_reclaimed`; `test_snapshot_tool::StaleLockTests::test_a_dead_run_of_this_machine_is_still_reclaimed`; `test_snapshot_tool::StaleLockTests::test_a_reboot_of_the_same_machine_is_not_another_place` |
| P29 | A restore that fails part way | If only large files are missing, the same command continues it and overwrites nothing; it refuses from another remote, another revision or a changed manifest. A failure in the clone or checkout still means deleting the folder | FIXED (0.10.22) | `test_snapshot_capture::ResumedRestoreTests::test_a_restore_that_failed_downloading_continues_when_run_again`; `...::test_a_continued_restore_does_not_overwrite_a_file_in_the_way`; `...::test_an_unfinished_restore_is_not_continued_from_something_else` |
| P30 | A restored folder snapshotted again | Refused, with how to go on | GUARD | `test_snapshot_tool::CodeRemoteRefusalTests::test_a_restored_folder_is_told_how_to_go_on_and_not_to_lift_the_guard` |
| P31 | A run killed while staging | Leaves `.git/index.lock`; every later run fails and says which file to delete | GUARD | `test_snapshot_tool::StaleGitLockHintTests::test_a_leftover_index_lock_is_explained_not_just_quoted` |
| P32 | Unused Git LFS objects, leftovers of killed uploads, old snapshot history | Nothing removes them; the library only grows | LIMIT | none (there is no LFS collector) |
| P33 | A snapshot lands while a payload delete run is deciding | Nothing is lost: objects are set aside first | FIXED (0.10.10) | `test_snapshot_payload::PayloadRetentionTests::test_a_snapshot_that_lands_while_gc_is_deciding_loses_nothing` |
| P34 | The machine's global git config or hooks (`core.ignoreStat`, `pre-push`) | Do not reach the vault; `ignoreStat` used to freeze files for good | FIXED (0.10.12) | `test_snapshot_capture::MachineGitConfigTests::test_a_global_hook_and_ignore_stat_do_not_reach_the_vault` |
| P35 | A graft file or replace ref in the environment | Ignored: it would narrow the history that deletes are decided from | FIXED (0.10.12) | `test_e2e_prune::PruneTests::test_a_graft_file_and_replace_refs_in_the_environment_change_nothing` |
| P36 | The remote's default branch was deleted | Restore still works | FIXED (0.10.12) | `test_snapshot_capture::RestoreTests::test_a_deleted_default_branch_does_not_stop_a_restore` |
| P37 | A file that cannot be examined (its folder lost the search bit) | Reported as unreadable; it used to leave the snapshot as deleted | FIXED (0.10.12) | `test_snapshot_capture::CaptureTests::test_a_file_that_cannot_be_stat_ed_is_not_taken_for_deleted` |
| P38 | Offline snapshots (`--no-push`) followed by one failed push | Kept; the retry used to drop them | FIXED | `test_snapshot_tool::PushRaceTests::test_offline_snapshots_survive_a_push_that_fails_once` |
| P39 | The server's listing gives no modification time for an unused payload object | Its age is unknown, so it is never set aside; the run says how many | GUARD | `test_snapshot_payload::PayloadRetentionTests::test_unused_objects_without_a_time_are_said_to_stay` |
| P40 | A nested repository's folder renamed by case | Recorded once, under the new name. Old spellings are dropped after its files are staged, on both routes | GUARD | `test_snapshot_capture::PortedCasePairTests::test_an_embedded_repository_renamed_by_case_is_recorded_once` |
| P41 | A second payload delete run overlaps a long one that is still setting objects aside | It times the first from its start (the run file is rewritten only at the end), and its own history download comes before its clock: a push has less time between its check and its ref write than the grace period says | LIMIT | none (needs a very long delete run) |
| P42 | One push carries several snapshots, and a delete run removes an object of an older one during it | Looked for after the push; uploaded again if the newest snapshot still has it unchanged, otherwise the run says which and exits 1 | FIXED (0.10.22) | `test_snapshot_payload::PayloadBasicsTests::test_the_look_after_the_push_covers_the_older_snapshots_it_carried` |
| P43 | `--reset-to-remote`, then a later push and delete run | The abandoned snapshots stay in the reflog for 30 days, but their large files can be collected sooner | LIMIT | none |
| P44 | A ref folder holds a numbered copy (`snapshot (1)`, left by a ref created twice) whose commits no branch reaches, then a payload delete run | The run stops and names it, as for a conflict copy. Before, those commits' objects counted as unused | FIXED (0.10.23) | `test_snapshot_payload::PayloadRetentionTests::test_gc_refuses_when_a_ref_is_a_numbered_copy` |
| P45 | A restore onto a disk that cannot hold the name of a large file | The file is left out with a warning, and the run ends saying not everything was restored. Before, it ended "complete" or "verified byte-exact" | FIXED (0.10.23) | `test_snapshot_capture::ResumedRestoreTests::test_a_large_file_this_disk_cannot_name_is_not_called_restored` |

## 7. Commands

| ID | Case | What happens | Class | Tests and evidence |
|---|---|---|---|---|
| C1 | `check-auth` answered 200 with something that is not an account (a proxy, a login page, `{}`) | An error, not "authenticated" | FIXED (0.10.16) | `test_cli::TestCLICheckAuth::test_check_auth_with_an_object_that_names_no_account_is_an_error` |
| C2 | `desktop-url` of a library's top folder | The URL means the library's default folder `/git-repo`; a note says so; a library with no recorded server uses the default account's and says so | GUARD | `test_cli::TestDesktopUrlOfALibraryTop::test_desktop_url_of_a_library_top_folder_says_what_the_url_means` |
| C3 | `repair` of a truncated pack | Names the pack and says to delete it and its `.idx` by hand; after that it rebuilds from a full clone. It never deletes a damaged pack itself | GUARD | `test_repair`; probe `doctor_repair.py` (Pro) |
| C4 | `repair` when the repository and the temporary folder are on different drives | Works | FIXED (0.10.15) | `test_repair` |
| C5 | `doctor` and `check-safety` with the safety checks switched off | Say so instead of saying the checks passed | FIXED (0.10.15) | `test_r61_commands` |
| C6 | `login` with an unreadable credentials file | Keeps the file | FIXED (0.10.15) | `test_login` |
| C7 | `set-head` whose write the server answers with success and does not apply | The command reads HEAD back and fails | GUARD | `test_cli::TestCLISetHeadAndLFSTransfer::test_cli_set_head_fails_when_the_write_does_not_read_back` |
| C8 | `repair` of a URL with no branch or tag (a mistyped path) | Exits 1 and says nothing was checked | FIXED (0.10.20) | `test_repair2::Repair2Tests::test_it_needs_a_repository_in_format_2` |
| C9 | `repair --dry-run` with read-only access | Works: a dry run takes no lock and writes nothing, and says its answer can be off while a push or gc runs | FIXED (0.10.21) | `test_repair::TestRepair::test_a_dry_run_takes_no_lock_and_writes_nothing` |
| C10 | `repair` from a shallow clone | Refused; it used to report a ref repaired with its history missing | FIXED | `test_repair::TestRepair::test_a_shallow_clone_is_refused_and_uploads_nothing` |

## 8. The machine (ENV)

| ID | Case | What happens | Tests and evidence |
|---|---|---|---|
| E1 | The C locale with no UTF-8 mode | Git's output is read as UTF-8; a non-ASCII path survives | CI legs in `.github/workflows/ci.yml` (`test_ci_locale_legs::LocaleLegsTests::test_python_is_not_allowed_to_coerce_the_c_locale_away`) |
| E2 | No git identity | A test brings its own; a vault run says what to set | `test_snapshot_payload`, tests run with `GIT_CONFIG_GLOBAL` pointing at an empty file |
| E3 | A non-UTF-8 file name, a symlink, a name with a colon on Windows | Skipped on a volume that cannot hold it, tested elsewhere | `test_snapshot_tool::OddNameAndLockFailureTests::test_a_non_utf8_name_survives_an_exclude_run` (Linux CI) |
| E4 | A 4 GiB pack on Windows with `core.autocrlf=true` | Git stalls or truncates; the helper warns | `test_helper::CheckoutStallWarningTests::test_a_4_gib_pack_on_windows_with_autocrlf_warns` |
| E5 | pytest with its stdin capture on Windows | Breaks child processes (`WinError 6`); run the suite with `tools/run_tests_parallel.py` or `python -m unittest` | none |
| E6 | A branch or tag with non-ASCII characters where Python's file system encoding is ASCII (the C locale with UTF-8 mode and locale coercion off) | The helper starts itself again in Python's UTF-8 mode, so the name can be handed to git. Before 0.10.22 the push was rejected with an encoding error | FIXED (0.10.22) | `test_e2e::TestLeaseOptionsAsGitSendsThem::test_force_with_lease_on_a_non_ascii_branch` (run in that locale by CI); `test_quiet_failures::FailuresThatUsedToBeSilentTests::test_a_restart_into_utf8_mode_that_fails_is_said` |
| E7 | A restored executable | Gets the execute bit for user, group and others, whatever the umask | LIMIT | none |

## 9. What is not covered, and why

- A real wide-area network, two physical machines on separate networks, a proxy that retries or buffers, a cluster: none is reproduced. The drills use separate home directories, separate working folders and an injected slow or lossy link on one machine.
- A request that arrives very late (minutes to an hour): the server sets no deadline; reproduced only by the stall drill and the stub's `upload_lost_answer` fault.
- The server's rate limit under many real users.
- Large repositories: the maintainer's large vault is used for restore drills, not for races.

## 10. Adding to this page

When a review, a drill or a user report finds a case: add a row with the next ID of its section, say what happens and which class it is, and name the test (a unit or stub test if one can show it; otherwise a drill or probe, or `none` and why). `tests/test_edge_cases.py` checks that every `<module>::<Class>::<test>` named here exists.

## 11. The 0.12 work in progress

This section was the separate page `EDGE_CASES_0.12.md` of the specs tree until 2026-12-12; the two are one page now. **Status words:** the five classes above, plus **DESIGN** (a case the format 2 design answers or leaves; not built), **FIXED in 0.12** (fixed on the 0.12 branch, not released), **LEAD** (a reviewer's lead nobody has shown). The column `line` says 0.10, 0.12 or both. Rows here come from scans of triages, backlog and code (nothing was run for them) and from what building found; read them with that in mind. Format 2's rows are the first ones to turn into pinned tests as it is built.


#### Checked while porting (2026-12-11): folder ids, no flaw

0.10's contract test of folder ids ("a folder's id is its contents' hash") reads as if an undone change restores a folder's old id, against `PROTOCOL.md` F7. It does not test that: only "same while unchanged, different after a change". F7 stands (measured: an add then a removal returns the old id only within one second), and the blob store does not rely on the value coming back. The merged stub gives content-only ids by default and F7's model under `listing_ids`.

#### Left by the port (2026-12-11): spare copies are no longer deleted

With the released rule (no delete of a name that cannot be proved one's own), two writers of one object leave `<sha> (1)` beside it, in the blob store as in LFS and the payload. Nothing is wrong with the object; the copy uses quota. The blob store's collector should take numbered copies whose content matches, with a proof (see its D6). Pinned by `test_stub_fidelity::InterleavingTests::test_two_puts_of_one_object_with_one_held_between_its_listing_and_its_upload`.

#### Limits of repository format 2, as designed (draft 8, not built)

| Case | What happens | Status |
|---|---|---|
| An old client's `unlock --force` after `upgrade` | One old push can write into the old layout. The next 0.12 write sees it and stops until `upgrade` takes it in; nothing the log names is touched | LIMIT (detected, not prevented) |
| The library is restored, then a cleanup runs on a machine that never saw the newer state | Retired files may be forgotten before their month. The restored repository does not need them | LIMIT (recovery time only) |
| An older version (0.8, 0.9, 0.10) meets a repository in format 2 | Its ls-remote, clone, `fetch --prune`, push and gc all fail and change nothing; the empty marker, the valid empty pack and the never-expiring ticket are what do it | GUARD: `test_fence2::OldClientTests::test_v0_10_23` (also v0.9.13, v0.8.0; opt-in, `GRS_OLD_CLIENTS=1`; 3 minutes). Not yet run: tags 0.1 to 0.7, 0.11.3, the 0.12 release candidates, `unlock --force`, and a real server (does it accept an empty file as the marker?) |
| A push finds a file an older version wrote under `refs/` | It stops, writes nothing, and says an older version wrote there | GUARD: `test_fence2::StrayTests::test_a_ref_file_an_old_client_wrote_stops_the_push` |
| The first write of a new log is stored damaged | Found by the random writers of `test_log_random`: every reader then failed with "no log entry can be read", for good (class N). A log of at most 3 entries, all damaged, now counts as empty and the next writer goes on at the next number; longer ones still stop | FIXED in format 2: `test_repolog::UnreliableServerTests::test_a_creation_whose_first_write_was_damaged_is_written_on` |
| `upgrade` moves `refs/` aside with the folder-rename request | The request is the documented `dir` rename; it is implemented and tested only against the test server, and what a real server does has not been measured (a taken name, a large folder, Pro). The new name is never used before, so a taken name cannot arise | MEASURED on CE 13.0.29 (`tools/probe_format2.py`, 2026-12-12): the rename works and the files come with the folder; a rename onto a taken name answers success and stores `old-refs (1).pre2-test`, so the upgrade's check that the new name is listed catches it. Pro not yet measured |
| `upgrade` checks the copy of the packs by listing sizes | The design asks for every object reached in the old packs to be reached in `pack2/` alone. The code checks that each copied file is listed at its size and records each pack's SHA-256 (read when the pack was downloaded); every fetch checks that hash, so a bad copy is found loudly at the first fetch, not silently | LIMIT, weaker than the design; `test_upgrade2::UpgradeTests::test_every_branch_tag_and_pack_moves_and_nothing_is_deleted` |
| `gc` is handed a retired list with a name it must not delete | Only `objects/pack/`, `objects/pack2/` pack names and `refs.pre2-` folders are deleted; anything else in a list is left alone and said | GUARD: `test_gc2::ForgetTests::test_a_list_cannot_make_the_tool_delete_a_name_outside_the_allowed_ones` |
| A delete of old files is late, repeated or sent while a push runs | The entry that stops naming them is read back first; no name is used again | GUARD: `test_gc2::ForgetTests::test_the_entry_that_stops_naming_the_files_is_written_before_any_is_deleted` |
| A pack the log names is missing, the wrong size, or does not hash to its record | `repair` (run in a clone that has the objects) uploads the missing objects under a new name, lists them, and moves the old name to a *damaged* list that is never forgotten; nothing is deleted. A pack git cannot read, seen twice after complete downloads, counts as damaged; a failure to fetch does not | GUARD: `test_repair2::Repair2Tests::test_a_lost_pack_is_replaced_from_the_clone_and_the_old_name_is_kept_as_damaged` |
| `repair` is run in a clone that lacks the objects | The refs stay recorded as broken and are named; deleting or replacing those branches still works | GUARD: `test_repair2::Repair2Tests::test_a_clone_that_lacks_the_objects_says_which_refs_stay_broken` |
| Two pushers race for one log number (5 at once on a real CE 13.0.29) | The loser's file is stored beside the winner's as `<number> (1)` and stays there; the log skips it, every push ends ok, and the numbers stay contiguous. Nothing sweeps these copies yet (clutter, never read) | OPEN (clutter): `test_realserver::RealServerTests::test_concurrent_pushers_through_the_log_leave_no_conflict_copies` |
| An older version's `gc` run against an upgraded repository on a real server | Fenced: it waits on the never-expiring ticket, then fails with its own lock message and changes nothing (the real-server test hit it by mistake when its PATH found an installed 0.10) | FIXED (works as designed): seen in the real-server run; `test_fence2` covers it with old tags |
| Two first pushers make the folder `log` (or `objects`) at the same moment (Pro 13.0.29, 5 of 6 rounds clean, 1 left `log (1)`) | The server makes a numbered copy of the folder; the loser's files go to the plain name and are read back, the copy stays empty. Clutter (class C, M), never read by anyone. Nothing removes it yet: removing a folder is a new delete path and needs a design review | OPEN (clutter): `test_realserver::SharedUserTests::test_two_accounts_pushing_first_to_one_new_path_leave_one_history_and_no_copies` |
| A first push read the old `HEAD` file under a folder another first push was still making (Pro answers a read under a missing folder with a 500 page) | The helper now asks whether the repository folder exists, and only reads `HEAD` when it does (class D: only an explicit "not found" is "absent") | FIXED: same test |
| A first push fails after its pack was uploaded and before its log entry (any single write failing, 16 in turn) | Found by the ported fault-injection test: the leftovers (a pack in `objects/pack2`, the fence) made the next push read the path as "an old-format repository" and refuse for good (class N). Only the old layout's `objects/pack` decides that now; a listing that fails for an existing log still refuses to call the repository empty | FIXED: `test_fault_injection::TestAWriteThatFailsOnceLosesNothing::test_the_first_push_into_an_empty_library_path` |
| The fence's marker is a conflict-copy name | Listing refs, payload gc and `doctor` all warned about it or refused over it; each now leaves it out | FIXED: `test_fault_injection` (the warning made the healed push fail), `test_doctor2` |
| The empty-repository guard looked only at the old pack folder | A failed listing of the log read as "a new empty repository" in a format-2 repository; it now counts packs in both folders | FIXED: `test_e2e::TestRefsListingFailureIsNotSilent` |
| `upgrade` cannot be undone | It only goes forward; a rerun from any machine finishes it. Everything that can stop it is checked before the first write | by design |
| The log is damaged and there are two possible histories | `repair` keeps both: one as the repository, the other's differing branches as `<name>-before-damage`. A deleted branch can reappear | by design |
| A repair marks a file as damaged | It is never deleted, so its space is not freed | LIMIT |
| `gc --full` with little quota left | Needs room for a second copy; it says so before starting. Plain `gc` still frees space | LIMIT |
| A snapshot not pushed before a cleanup, whose source changed since | That version's large files are recorded as lost, the run ends in an error, later backups go on | by design |

#### Found while building format 2 (2026-12-12)

| Case | What happens | Status |
|---|---|---|
| A log that holds no ref, advertised with `@refs/heads/main HEAD` | git makes a half-made clone ("remote HEAD refers to nonexistent ref") instead of "cloned an empty repository". 0.10 does the same for a repository whose branches were all deleted but whose HEAD file remains | FIXED in format 2 (HEAD advertised only when its ref exists, `tests/test_helper_log.py`); OPEN in format 1 (class J) |
| The type check (`mypy`) had failed on two old tool files since 0.12 removed the 0.11 commands | The pre-commit gate was red for a reason unrelated to the change in hand | FIXED; `tools/soak_blob.py` and `soak_child.py` drove removed commands and were deleted on 2026-12-12 (`tools/soak.py` is the soak) |

#### Was: before any 0.12 work, bring over the 0.10 fixes (done 2026-12-11)

`wip/0.12` forked before 0.10.9 and lacks them. Known data-loss paths there: a push of `feature` replaces the folder `feature/*`; a stalled push overwrites a newer branch; payload gc deletes at once beside a running snapshot; `payload view --replace` deletes any folder of that name; object repair deletes by name; grafts and replace refs are not scrubbed for retention; the quoted lease, old-git and silent-failure fixes of 0.10.20.


---

### Part 1: from the 0.12 designs and code

### Scan D: edge cases, bugs, races and limits of the paused 0.12 blob store

Scanned 2026-12-10, read-only. No test, server or Docker run. "fixed-in-0.12" means built on `wip/0.12` (`53f8e5c`) per triage, changelog or code; tests were not run now. Much of it was never covered by full gates or a server drill.

Paths: code paths are under `E:\theera\code\grs-wip012` (`blob/` = `git_remote_seafile/blob/`). Sources are under `E:\theera\code\grs-specs`; `R34` means `DESIGN_REVIEW_TRIAGE_R34.md`, `R34R` the `_REST` file. Status `open` includes reviewer leads nobody verified (said in the row).

Root classes A to J are those of ROOT_CLASSES.md. New ones used here:
- **new: stale read** (a cache or replica answers from an older state)
- **new: budget/scale** (fail-closed work that never finishes)
- **new: copied store** (listed times are the clock, and a copy or restore moves them)
- **new: outside reference** (something the store cannot see needs the bytes)
- **new: branch drift** (a fix exists on another line only)
- **new: gap** (missing test, doc, or feature)

#### 0. Before resuming: state of the branches

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| None of the tags v0.10.8 to v0.10.19 is an ancestor of `wip/0.12` (79 commits of v0.10.19 are missing; merge base is from the 0.11.2 era) | A few fixes were redone by hand (`gc -k`, per-run pack names, LFS settle). The later 0.10 fixes to shared code (ref-folder data loss of 0.10.9, conditional ref writes, lease cap, repair without delete, quiet-failure rules, 0.10.20) need a merge and a check one by one; each was not checked here | open | new: branch drift | `git merge-base --is-ancestor v0.10.8 HEAD` false; checked for .8, .9, .14, .19 | STATUS.md lines table (checked in git) |
| `wip/0.13` (`d3ff6ac`) predates the round 34+ fixes and still has both round 34 data losses | No 0.11 write lock (`KNOWN_FEATURES ro_compat` empty); a listed permanent record answering 404 is not made `NotFresh`; no per-send tombstone names, no settle witness, no `proof.py`. Must be rebased before anything is built or run from it | open | new: branch drift | `grs-wip013/git_remote_seafile/blob/store.py:36`; `grep -c _settle_witness overlay_gc.py` = 0 | R34 S-4; R34R S9 |
| Release candidates rc4 to rc7 are unsafe with `auto`; mixing them with rc8+ on one store | rc6: loss by a late rename; rc4 to rc7: loss with lagging listings, and they read new tombstone names as an unknown run | LIMIT | new: branch drift | CHANGELOG rc7, rc8 | R35, R36, R37 F5 |
| Last full suite, deep models and Docker drills predate much of the code | Not run on the head: full gates, deep models, CE/Pro drills, the final `wip:` commit | unmeasured | new: gap | RELEASE_CHECKLIST_0.12.md 1 (unchecked rows) | R36 "State"; WORKLIST step 7 |

#### 1. Store format

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| A store copied by upload or sync loses listed times; the guard cannot see every copy | Layers read as late, so live objects can be called due. Guard (late parent, `origin`, more than max(5, 5%) late) misses: a store with no `origin` and no parent chain; re-upload of at most 5 tips seen by a machine with no cache | LIMIT (guard built) | new: copied store | `blob/overlay.py:394-425`; `tests/test_overlay_origin.py`; guide "Known limits" | R40 F1; BACKLOG "A copied 0.12 store" |
| Late layers can never be removed safely; enough of them stop freeing for ever | The late-layer repair was built, found able to switch off the copy guard, and removed. `status --accept-late` (rule H) deferred | LIMIT | new: copied store | `tests/test_overlay_origin.py::test_late_layers_a_restart_replaced_are_not_counted` | R34R O C4; R39 #1; R40 |
| An undo's deadline (`expires`) is written by the writer and trusted by every reader | A wrong or hostile writer can make a late undo count after bytes were freed. Proposed rule: a safety date a reader can compute, it computes | open (to check before format freeze) | E | `blob/overlay.py:176`, `:355` | R34R O A3 |
| One unreadable or invalid file under `layers/`, `pending/`, `deletes/`, `settings/` stops all freeing | Writers note it and go on; `status --repair` removes it. Fail closed by design | LIMIT | D | `blob/overlay.py:394-405` | BLOB_FORMAT_V1 s.4; D37 |
| Records are never compacted; cold read costs every record | History only grows; first look reads all (3 to 4 requests a record without zip; about 170 MiB memory at 500,000 entries). Compacted head snapshot only reserved (`needs: checkpoint`) | LIMIT | new: budget/scale | guide "Speed and scale"; rollout log: cold `status` 165 requests at 10 layers | BACKLOG 1c, 10; R29 B |
| One put is one layer, capped at 16 MiB stored (about 320,000 files) | A larger put is refused; it is not split | LIMIT | new: budget/scale | BLOB_FORMAT_V1 s.2 rule 4 | R29 B |
| Reserved fields no writer produces (`links.followed`, `pending.for="undo"`) | Kept by maintainer decision; any reader must accept them | LIMIT | new: gap | BLOB_FORMAT_V1 s.2 | R34R; WORKLIST |
| No second decoder of the format has been written from the golden vectors | Escape or integer rules could be wrong at the freeze | open | new: gap | design only | R34R s.8 |
| Listed record that answers 404 was dropped, and the object it kept was deleted | Now only `pending/` may vanish; anything else is `NotFresh` | fixed-in-0.12 | D | `blob/overlay_put.py:369-376`; `test_overlay_round34.py::AListedRecordThatCannotBeRead` | R34 G-D1; FIX_DESIGN_R34 s.3 |
| A future record was called invalid and deleted by `status --repair`; settings untyped; unbounded record downloads | `v`/`needs` judged first; typed settings with `seq`; size caps | fixed-in-0.12 | D | `test_overlay_round34.py::WhatTheFormatAccepts`, `::NoRecordIsReadWithoutACap` | R34 G-D15, G-D4; R34R G D16 |

#### 2. Put

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| A put that takes longer than the fixed 24 h lease stores nothing that counts | Its layer is late and ignored; housekeeping elsewhere may free what it uploaded; the restart can repeat for a very large tree. No renewal | LIMIT | E | `blob/settings.py:15`; guide "One put has 24 hours" | R34R O B1; BLOB_FOR_A_PERSON s.4 (4) |
| A put deletes an object by its own hash name after one listing (wrong size or wrong bytes) | No server delete is conditional: a held-up or repeated delete can remove a good object another writer stored under that name meanwhile. Proposed: compare file id just before | open (accepted residual) | A | `blob/store.py:547-568` | R36 delete sweep; R38 R8; R42 Q3.6 |
| An upload reply does not say who got the plain name | With 2 or 4 writers nearly every reply claims it; the second copy is `name (1)`. Any delete or move decided from a reply is unsafe; named suspect: `client.py` `replace=False` wrong-size delete | open (the suspect was not re-checked on this head) | C | measured 1,000 trials CE and Pro | MEASUREMENTS_PRUNE.md "Same-name upload race" |
| "Already there" is decided without a witness | A lagging replica can make a put say stored while the view no longer holds the file. Also a put still hashing has no pending file, so cannot be seen | open (witness); LIMIT (hashing window) | new: stale read | `blob/cli_put.py:104-132` (function only read) | R34R O B2; BLOB_FOR_A_PERSON s.5 rule 6 |
| Numbered copies `<sha> (N)` in `blobs/` are never freed | The collector deletes nothing (four rounds of defects); it renames back an only copy and reports the rest. 37% of two-machine kill points left copies | LIMIT | C | `blob/overlay_gc.py:489-541` | R33 A9; R30; DECISIONS |
| A numbered copy over 256 MiB that may be the only copy is not checked | Only a note asking the user to rename it in the web interface | LIMIT | C | `blob/overlay_gc.py:486` | R39 #7 |
| A refused or expired reused upload link ends batching | Any non-200 POST stops the batch; the rest goes one file at a time (safe, slow) | open (low) | B | `blob/batch_put.py:72-74` | R39 #9; R34R O D1 |
| 429 handling on uploads: unchecked leads | A 429 outlasting the rename retry fails a large upload; the upload link waits twice; batched fallback adds requests while throttled | open (unchecked) | B | design only | R32 "Unchecked leads" |
| Batched put under real conditions | No soak with per-request latency, no kill that skips `finally`, no two writers on a real server, no proxy nonce, no 429 over many POSTs. Batched upload ships on | unmeasured | F | `SFBLOB_NO_BATCH` | BACKLOG 11f; F36 |
| Request cost of put | `proved_presence` is O(the store) (256 listings for a put that stores nothing; one changed file of 300 about 210 requests). A `blobs/` listing cache was left out on purpose: a wrong row skips an upload | LIMIT | new: budget/scale | MEASUREMENTS_0.12.md | R29 B; R32 "Not for 0.12"; R34R s.7 (0.13, not decided) |
| Very large files | Tried to 5 GiB; 50 GiB unmeasured; last-chunk wait behind a proxy with 60 s timeout; no resume (RESUME Part B not built) | unmeasured | B | PROTOCOL s.10 | PLAN_0.12 B, C5 |
| Stale-confirm after batch moves, pin-first ordering, duplicate large file not rechecked, "stored" with a lost layer write | A put could report success for bytes that were absent or other | fixed-in-0.12 | B | `test_overlay_round30.py`; CHANGELOG rc7 | R30 #1; R33 A2; R34 G-D10 |

#### 3. Get

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| On a shared store another account's files restore into my home on `get .` | One namespace; new files are written without a word about who stored them (only a "differs" skip names the writer). Hidden or startup paths are not held back | open | G | `blob/cli_read.py:248`; no other `modifier` use in get | R34 O3; WORKLIST step 5; FIX_DESIGN_R34 F6 |
| Windows-hostile names (`CON`, `a:b`) are stored and cannot be restored there; case or NFC/NFD twins restore one of two | Reported and skipped (exit 4) | LIMIT | H | `tests/test_overlay_nfd.py`; BLOB_NAMES s.5 | R34R DeepSeek; guide |
| A migrated or bridged name over the file system's length limit cannot be restored | Judged "take" in round 34; no evidence it was built | open (unchecked) | H | design only | R34R S E1 |
| `get` hashes an existing file in full to say "already there" | Slow on large trees; no hash cache on get | open (low) | new: budget/scale | `blob/cli_read.py` (`_sha256(tpath)`) | R33R DeepSeek |
| Only mtime and executable bit are kept; symlinks and special files skipped | Permissions, owners, ACLs, xattrs lost | LIMIT | H | guide "What is stored" | BLOB_NAMES s.5.6 |
| Cache and config files may be readable by other users on POSIX | No restrictive mode set for the record and hash caches | open | H | no chmod/0o600 in `metacache.py`, `hashcache.py` (grep) | R33 batch B; R34R G D18b |
| Zip download edge cases | One missing name fails the whole task (500); at most about 108 names; folder over 100 MB fails in the progress poll; one real server answers 404 to every progress request. Handled by fallbacks | fixed-in-0.12 (Pro limits unmeasured) | F | PROTOCOL F30, F32, F37; `test_overlay_zip_get.py` | R30 #5; R32 A4 to A6 |

#### 4. Delete and undo

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| The only safety net after a free is Seafile's trash and history | Owner can empty the trash or shorten history later; the tool cannot see or stop it. History must cover wait + 7 days at the time of the run | LIMIT | new: outside reference | `blob/overlay_hk.py:147-156`; THREAT_MODEL | BLOB_FOR_A_PERSON D12; ONE |
| Bringing an object back from the trash reads only a bounded window | At most 200 chunks (documented as newest 10,000 items); the server ignores the path filter; every batched put adds a trash item. Older objects need a manual restore on the web. Only 3 entries per object are tried | LIMIT | new: budget/scale | `blob/recover.py:126-158` | R30 (Opus); guide; R25 A2 |
| A revert onto a taken name replaces the file there; on Pro a revert into a missing folder answers 500 | Revert only never-reused names; Pro cure (make the folder first) not verified | unmeasured (Pro cure) | C | measured M2 | MEASUREMENTS_PRUNE M2 |
| A put listed in the same second as a delete | Cannot be told from a stale read: `NOT confirmed`, exit 1, no retry | LIMIT | E | guide; `blob/overlay_ops.py:236-241` | R28 A28-1 |
| `undo` falls back to an unproved read when it cannot get a proved one | It can report files "back" from a read as old as the one it started with | open | new: stale read | `blob/overlay_ops.py:331-334` | R33 unchecked (Gemini B2); R28 Opus 3 |
| `delete` removes history, so an older file at a parent name can come back; ties between two puts that did not see each other are broken by id | By design; surprising | LIMIT | C | BLOB_FOR_A_PERSON s.5 rules 1, 7 | R13 |
| Undo window is an hour shorter than the wait; space may return up to a day late | Wait at least 2 hours; no daemon | LIMIT | E | guide "How safe a delete is" | R27 E2 |
| No `mv` | A rename is delete plus put (no upload) | LIMIT | new: gap | guide | R27 C |
| `delete FOLDER` said deleted while files stayed; `delete +abs/e` removed a whole drive; `delete --at` overrode another machine's undo; unproved delete exited 0; retry hid a concurrent put or re-deleted an undone one | All reproduced and fixed | fixed-in-0.12 | A | CHANGELOG rc6, rc7; `test_overlay_undone.py` | R33 A10; R27 C2; R34 G-D7, G-D8; R28 2.1 to 2.3 |

#### 5. Housekeeping and gc

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| A rename or delete request repeated on the way, after the name was freed and reused | Loses an object: no server delete or rename is conditional. Per-send tombstone names cover late (not repeated) requests | LIMIT (accepted 2026-12-04) | A | `tests/test_proof_model.py::test_a_reused_quarantine_name_loses_and_a_repeated_request_is_what_is_left`; THREAT_MODEL "Known gaps" | R36 L1; PROMISES 17 |
| The work after the renames outruns the 120 s budget on a large store with a slow link | About 5 listings per fan-out folder, sequential (1,351 listings at 5,000 files, about 100 s at 75 ms): nothing is ever freed. Fix designed (size the batch by folders, list in parallel), not built. Blocks recommending `auto` there | open (design only; stub measurement) | new: budget/scale | `blob/overlay_gc.py:53-57`; MEASUREMENTS_0.12.md | HOUSEKEEPING_COST 1, 3; R35 S1 |
| The re-read has 3 tries with no pause | On a store with many writers the run ends dead after renaming; a later run adopts and may do the same | open | new: budget/scale | `blob/overlay_gc.py:279` (`proof.again`, `ROOT_TRIES = 3`) | R35 S2; HOUSEKEEPING_PROOF q2 |
| Every deadline rests on the server's listed times | A clock step or two nodes apart by more than the 1 h drift frees early or late (step back measured: times go backwards) | LIMIT | E | `blob/settings.py:14`; PROTOCOL F25, F29 | guide |
| The history guard reads at most 100,000 commits inside wait + 7 days | A very busy library (100,000 small deletes are about 100,000 commits) blocks freeing until they age out | LIMIT | new: budget/scale | `blob/overlay_hk.py:117-144` | R28 P1; R29 B |
| A run frees about 500 to 1,000 objects; one run a day (an hour if work is left) | 50,000 deletes take about 100 runs; a store nobody touches frees nothing | LIMIT | new: budget/scale | guide | R27 D1; R28 B |
| Cost of a run on a real store of 100,000 objects | Only stub request counts; the stub-to-Docker 20% check was not done; the renames' time floor was dropped for want of this | unmeasured | F | MEASUREMENTS_0.12.md; HOUSEKEEPING_COST step 0 | RELEASE_CHECKLIST 4; R33R S-2 |
| A blocked run still adopts and renames dead runs' tombstones every time | Churn with nothing freed | open (low) | new: budget/scale | `blob/overlay_gc.py:143` (adoption not gated on `blocked`) | R34R S C3; R28 Opus 1.c |
| Pro race probe once left puts failing and 3 files wrong or missing | Passed on rerun; never explained (probe did not print why). Treat as a possible loss; keep the probe in every drill | unmeasured (unexplained) | A | no log of the cause | R34 "Docker, Pro race probe" |
| Interleavings are covered by soaks, kill sweeps and models, not proved | Models have one object / one housekeeper limits; the simulator does not find round 35's losses; `hk_model` and others have stale rows | LIMIT / open | F | `tools/proof_model.py`; guide | R36; BACKLOG 8; P5 mixed soak open |
| Stub is not Seafile (folder ids, multipart limits, throttling only on GET, move into missing folder, no organic trash) | Safety tests can pass on behaviour the server does not have; no contract test for blob endpoints | open | F | design only | BACKLOG P6, 11j; ROOT_CLASSES F |
| Kill during pruning leaves `.done` and `settle-*` files | Litter; no loss | open (low) | B | `blob/runs.py` `files_of` | R35 M1 |
| `Settled`/`Reread` are only labels and the proof boundary test sees one way of writing a retry | A new caller can bypass the proof; restructure R1 only partly done, R4 not | open | new: gap | `tests/test_proof_boundary.py` | R37 F2, F3; RESTRUCTURE_0.12 |
| Orphan staging folders | Removed only in `auto`; in other modes they stay and cost quota | LIMIT | B | `blob/overlay_gc.py:544` | R30; BACKLOG 11h |
| Late rename after the settle witness; vanished pending body skipped; run reading an older state; sweep adopting a live run; `status --repair` deleting a good record after a cut download | Each was a reproduced data loss | fixed-in-0.12 | A / new: stale read | `tests/test_proof_model.py`; `test_overlay_reread.py` | R35 L1, L2; R36 L1, L2, R1 |
| Housekeeping starved while another machine wrote | Whole run refused by one new object | fixed-in-0.12 (race probe passed CE and Pro) | new: budget/scale | `test_overlay_busy.py` | R34 O2; HOUSEKEEPING_PROOF |
| Big delete never freed (budget livelock; history guard capped at 4,000 commits); `status` pulled freed objects back from the trash; `free --dry-run` deleted | Fixed | fixed-in-0.12 | new: budget/scale | `TheBudget` tests; CHANGELOG | R28 1, P1, P2; R27 C1; R33 A8 |

#### 6. Locking and several writers (other versions, other machines)

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| A 0.11 process already past its marker check can still write while or after `migrate` locks the store | Its object may be unnamed and later freed. "Stop 0.11 machines first" is a manual promise; the second listing narrows the window only | LIMIT | G | `blob/store.py:327`; FIX_DESIGN_R34 s.2.4 | R34 O1; BACKLOG "No safety on manual verification" |
| The 0.11 write lock (`ro_compat: ["overlay"]`) was checked against 0.11.0/0.11.2 on the stub only | If a real server or client differs, a 0.11 writer can add references the keep set never sees | unmeasured | G / F | `test_overlay_round34.py::AStoreThat011MayWriteIsNeverFreedFrom` | FIX_DESIGN_R34 s.2.1; R34R release bar (c) |
| Writers that ignore everything: web UI, desktop sync, a person | Can delete or replace anything; history is the way back | LIMIT | G | THREAT_MODEL "Not defended" | PROTOCOL s.5 |
| Removing 0.11 pins (which unblocks freeing) has no check that no 0.11 machine still reads them | Manual step | open | G | `blob/overlay_hk.py:218` | BACKLOG manual-verification table |
| No minimum-version marker that older 0.12 candidates obey | Old candidates beside new ones is only warned about in text | open | G | design only | BACKLOG "Mixed versions" |
| Two writers on a real server with 429s; second writing machine in the real-store weeks; a killed real process mid-run; 0.11.2 against a migrated store | All listed as release bar, none done | unmeasured | F | RELEASE_CHECKLIST; WORKLIST step 7 | R34R s.3; BACKLOG P5 |
| Git remote on this branch: the push lock cannot be made sound | Safety must not depend on it; a repeated ref delete removes a newer value (kept as expected failure) | open | A / E | `tests/test_hostile_remote.py::ARepeatedDelete` | R42 Q2; R43; R47 |
| Git remote on this branch: unsafe delete rows and the proposed format 2 (write-once ref log, union gc with per-run names, no lock) | Only per-run names, `gc -k` and fresh reads are built; the redesign, fences and migration are undecided. `gc` keeps unreachable objects (secrets included) | open / LIMIT | A, G | `git_remote_seafile/gc.py:1165` (`repack -k`); `tests/test_delete_inventory.py` | R43, R44, R46, R47 |
| Payload gc re-checks refs only every 25 objects or 10 s; `gc-pending.json` rewritten by two; hidden `gc-seen.json` reads as first run | Known windows on this branch (check against what 0.10.x later fixed) | open | A / D | design only | R38 R5, R6, R7, R9; R50 |

#### 7. Server behaviour the design rests on

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| Listings must be current across nodes: a licensed cluster behind a load balancer was never tested | Every proof assumes a root that shows a witness is newer than it. One Pro node and two servers on one volume were fresh | unmeasured | new: stale read | PROTOCOL F26, F29 | R16 J26; PROTOCOL F1b |
| A caching proxy or lagging replica serves old listings | Measured real on CE with a caching nginx. Defence: nonce, witness, folder-id chain (`oid` header). A cache that ignores the nonce still defeats cache admission of records; on Pro behind a proxy unmeasured | unmeasured (Pro); LIMIT (misconfigured proxy) | new: stale read | PROTOCOL s.10 M1 to M6; `blob/freshness.py` | R30 "Open" |
| A folder id must change with every write under it and be a function of its entries | Measured for change (not within one second for an undone write); "function of its entries" is from memory, needed before any 0.13 `blobs/` cache | unmeasured | F | PROTOCOL F7 | R34R s.7; R33 "stub mode" |
| No upload link lifetime bounds when an upload lands | A body trickled for 3,720 s still landed (CE and Pro). Any grace period is a margin, not a bound | LIMIT | B / E | measured M5 | MEASUREMENTS_PRUNE M5 |
| Library restore is detected only by the commit text "Reverted library to status at" | Whole-library restore measured; folder- or file-level restores never measured against `last_revert`, so freeing is not paused after one | unmeasured | F | `blob/overlay_hk.py:95`, `:120-144` | ARCHITECT_BRIEF weak spots; DECISIONS; R25 A3 |
| History retention expiry itself | Never run (needs more than a day) | unmeasured | F | none | MEASUREMENTS_PRUNE M3 |
| Only the owner can read the history limit; Pro hides folders from non-owners with identical folder ids | Non-owners cannot free (CE); Pro non-owner writes and department libraries refused; the `oid` chain proves nothing about hidden folders | LIMIT | D / G | PROTOCOL F24; guide | R14; checklist 3 |
| A retried upload lands twice (`name (1)`, same time); `replace=1` moves the listed time | Write-once files must use `replace=0` and take times from a listing | LIMIT (handled) | C | PROTOCOL F28 | BLOB_FORMAT_V1 s.5 |
| 3,000 requests a minute per account; up to 30% of a burst refused | Big jobs slow; no client-side rate cap | LIMIT | new: budget/scale | PROTOCOL F31 | BACKLOG 11, 18 |
| Measured on 13.0.29 containers and one 13.0.30 server only; Go fileserver, slow disks, zip/two-account/small-put limits on Pro unmeasured; encrypted libraries not offered | Behaviour elsewhere unknown | unmeasured | F | guide "Where it was tried"; PROTOCOL F32 to F35 | R47 measurements list |
| Parallel moves and mkdirs measured only on one node with a fast SSD; thread safety of a shared `requests.Session` | No failure seen | unmeasured | F | `parallel_moves_*.txt` | BACKLOG 11l; R34R G D17 |

#### 8. Migration, release and platforms

| case | what happens | status | root class | evidence | source file and id |
|---|---|---|---|---|---|
| A 0.11 object with no pin, named by a dead put's pending file, was skipped by `migrate` and freed | Fixed by naming every object and locking the store before anything is freed | fixed-in-0.12 | new: outside reference | `blob/overlay_hk.py:397`; `tools/mutations_overlay.py` rows | R34 O1; FIX_DESIGN_R34 s.2 |
| A 0.11 pin kept nothing after `migrate`; a pin written while `unpin` ran was deleted with the folder | Nothing is freed while any pin is listed; `unpin` leaves the folder | fixed-in-0.12 | new: outside reference | `test_overlay_round34.py::APinWrittenWhileUnpinRuns` | R33 A1; R34 S-1 |
| 0.11 `sha256:` references kept in git need a replacement before 0.11 code is removed | No replacement designed | open | new: outside reference | UPGRADING (deprecation) | FIX_DESIGN_R34 s.6.5 |
| A name deleted under `migrated/` comes back on a later `migrate` while a pin still names it | Documented | LIMIT | new: gap | `blob/overlay_migrate.py:95-130` | DECISIONS "Migrate"; R33R |
| PROMISES row 15: after undo, a name under `migrated/_unpinned/` does not come back after a second `migrate` | Marked broken. By reading, the lock now stops the second collection, so probably unreachable; no test, row never closed | open (unverified) | new: gap | `blob/overlay_migrate.py:127` | PROMISES 15; R33 B6; R34R S10 |
| 0.11 kept no mtime or executable bit | Migrated files get the migration's time, not executable | LIMIT | new: gap | DECISIONS "Migrate" | BLOB_FOR_A_PERSON s.11 |
| Payload bridge: one library only, quota counted in full, untried at 50,000 objects (about 2,700 requests) | Limit | unmeasured | new: budget/scale | guide | R28 F |
| The release switch is not made: all three blob console scripts still point at 0.11's CLI | Needs the maintainer's yes; `tombstone` mode to be hidden after the first real `auto` run | open | new: gap | `pyproject.toml:65-67` | RELEASE_CHECKLIST 7; R33R |
| Real-store weeks not done on final code; the report-only week (old code) says done, `finish` not run | Library history left at full and the scheduled task still present until `finish`; `tombstone` and `auto` weeks never run | open | new: gap | rollout-week `log.txt` 2026-12-09 "THE WEEK IS DONE" | BACKLOG 4; STATUS waiting 4 |
| Linux/WSL and macOS never run for real; macOS 0.11 put log moved with `appdirs` | Paths only unit-tested | unmeasured | H | guide; checklist 4b | R34R O F2 |
| Promises with partial or no test: dry run over every command, `migrate` leaves old files unchanged, zip/listing transport errors; guide says empty folders "have not been tried" although folder times now store them | Documents ahead of tests, or stale | open | new: gap | PROMISES 7, 8, 10; guide "What is stored" | BACKLOG P2 |
| Fixes with no test of their own: push cleanup, several trash entries, copy-size limit, push wait cap, `MOVE_FAILURES`, `mkdir_many` copy cleanup | Can regress silently | open | new: gap | design only | R39 Tests; R31 Open |

#### Not covered by this scan

- Raw reports in `history/reviews/` were not read. `history/triage/` R10 to R24 were only searched by keyword (their items are design rounds before the code; R25 was read).
- STORE.md was read to D11; `offload`, range reads, `serve`, names and `scrub` there are unbuilt 0.11-era designs and are not listed as cases.
- DESIGN_BATCHED_TRANSFER.md, DECISION_INDEX.md and PROPOSAL_D129 (superseded by BLOB_NAMES.md) were not read in full; their outcomes were taken from the triage files.
- Old low-priority CLI and text items of rounds 31 to 34 (messages, docstrings) are left out on purpose.


---

### Part 2: from review triages 27 to 39 (rows marked 0.10 or both are also in the main catalogue)

#### Candidates, most severe first

| # | case (one line) | what happens today | line | status | root class | evidence | source |
|---|---|---|---|---|---|---|---|
| 1 | 0.12 payload gc deletes at once while another machine pushes a snapshot that reuses the object | Refs are compared before the first delete, then only every 25 objects or 10 s; a push landing in between can lose objects it names. 0.10 replaced this with set-aside (catalogue G9 names only "older than 0.10.10") | 0.12 | LIMIT | A | 012:git_remote_seafile/snapshot/payload_gc_run.py:53-54, :707-730; 012:tests/test_delete_inventory.py (payload_gc row, "UNSAFE"); PayloadRetentionTests::test_a_push_that_lands_while_gc_is_deciding_stops_the_deletion pins only the first check | R38 R5 |
| 2 | LFS or payload repair of a wrong-size object deletes the object's name after one more read | Delete then rename: a writer that stored the good object between the read and the delete loses it; the LFS comment says "narrowed, not closed". 0.10.18 overwrites instead (F9), 0.12 does not have that | 0.12 | LIMIT | A, C | 012:git_remote_seafile/lfs.py:134-186; snapshot/payload_upload.py:395-416; inventory rows `_settle_object_name`, `_commit_object` = UNSAFE | R38 R7, R8, R9 |
| 3 | `payload view --replace` onto a folder of the user's own with that name | The folder is deleted if it exists; there is no marker or folder-id proof. Catalogue P1/P2 are 0.10 only (found while verifying, not in my sources: 0.12 lacks the 0.10.16/17 view fixes) | 0.12 | LIMIT | A | 012:git_remote_seafile/snapshot/payload_view_run.py, `payload_view`, the `dir_exists` / `delete_entry(rid, root)` block | found while verifying R38 |
| 4 | A shared 0.12 store: another account's new files are restored into my home by `get .` | Every stored name not starting with `+` is written if nothing is there (dot files, startup folders included); the writer is named only when a local file differs | 0.12 | LIMIT | new: another writer's content trusted as one's own | 012:blob/cli_read.py:37-38, :240-251; TheGetNamesTheWriter covers the "differs" case only | R34 O3; R34_REST "others' files into my own place need a word" |
| 5 | A store copied by upload or sync that the copied-store guard cannot recognise | Listed times are all new, so deadlines are wrong; the guide says a store with little history, or a re-upload of a few newest records, "may pass" and then be freed from | 0.12 | LIMIT | E, G | 012:SFBLOB_GUIDE.md:200; blob/overlay.py:409-425; TheGuard (test_overlay_origin) pins what is caught | R39 #1 and the guard built after it |
| 6 | A 0.11 `put` already past its marker check while `migrate` locks the store | Its object can land after the second naming pass; nothing names it, although the 0.11 user holds a reference to it. If 0.12 later names and deletes the same bytes it is freed. Only the message "stop any that is writing now, and run migrate once more" | 0.12 | LIMIT | A, G | 012:blob/cli_setup.py:121-125; FIX_DESIGN section 2 step 4 | FIX_DESIGN_R34 section 2 |
| 7 | A rename or delete repeated on the way after its name was used again (blob store) | A repeated quarantine rename or a delete by name takes the newer file; one name per send protects against late sends only | 0.12 | LIMIT | A, B | 012:THREAT_MODEL.md:23; WhatMayBeProvedSeparately::test_a_reused_quarantine_name_loses_and_a_repeated_request_is_what_is_left | R36 L1 residual |
| 8 | A late delete of a wrong-size `blobs/<sha>` lands after another writer stored the good object | `_drop_wrong_size` / `_drop_object` delete by name after one listing | 0.12 | LIMIT | A | 012:blob/store.py:546-568; no test | R36 delete sweep; R38 R8 |
| 9 | A snapshot run whose objects stay uploaded (or reused) but unpushed for longer than the payload grace period | Retention sets them aside, then deletes. The push takes aside objects back or re-uploads, but if the source file changed those bytes are gone and the push is refused. G8 covers only git `gc --prune` | both (documented for 0.10) | LIMIT | A, E | 010:PAYLOAD.md:456 (A6); tools/_snapshot/75_payload.py:577-600; PayloadRetentionTests::test_a_push_takes_back_an_object_set_aside_since_its_snapshot_was_made | R38 R5 (0.10 form) |
| 10 | `payload/gc-seen.json` deleted, or not shown by a listing | Reads as a first run: the lost-history fence is silently off for that run. A listed but unreadable file does stop it | both | LIMIT | D | 010:tools/_snapshot/72_payload_guards.py:226-247; LIMITATIONS.md:34 (says "removed"); PayloadRetentionTests::test_a_listed_fence_baseline_the_file_host_will_not_serve_is_not_a_first_run | R38 R6 |
| 11 | Full `gc` reads a ref from an older state (cache, late write) | Once deleted the pack of the newest commit. Now `repack -k` keeps every object and gc output packs get a per-run name. Not in the catalogue | both | FIXED | A, D | 010:git_remote_seafile/gc.py:1153-1170; test_gc_keeps::AnOldRefAnswer::test_the_newest_commit_survives_a_gc_that_saw_the_ref_before_it | R38 R2 |
| 12 | A push lands while payload retention is deciding, or an object is removed between the push's check and the push | Nothing is lost: set aside first; the pushing run lists again after the push and re-uploads. Section 6 of the catalogue has no retention row | 0.10 | GUARD | A | PayloadRetentionTests::test_a_snapshot_that_lands_while_gc_is_deciding_loses_nothing; PayloadRetentionTests::test_an_object_deleted_between_the_check_and_the_push_is_put_back | R38 R5 |
| 13 | Two LFS writers repair one damaged object (0.12 code path) | Once left nothing under the name while one reported success; now a settle moves only its own copy. Narrowed only, see row 2 | 0.12 | FIXED | A, C | 012:tests/test_lfs.py:111 (test_a_damaged_object_is_repaired_with_the_own_copy_and_another_writers_copy_stays), :155 | R38 R1 |
| 14 | A listed layer or delete record answers 404 | Once silently dropped and a live object freed; now the read is incomplete and nothing is freed | 0.12 | FIXED | D | AListedRecordThatCannotBeRead::test_no_permanent_folder_may_be_missing | R34 G-D1 |
| 15 | An unpinned 0.11 object, referred to only from outside the store | Once freed by an `auto` run; now nothing is freed from a store 0.11 may write to | 0.12 | FIXED | G | AStoreThat011MayWriteIsNeverFreedFrom::test_without_the_lock_nothing_is_renamed_or_deleted_and_it_is_said; PinsStopFreeing::test_a_migrated_pin_keeps_its_object_until_it_is_unpinned | R34 O1; R33 A1 |
| 16 | A rename lands after the housekeeper's witness, or a listed pending file's body is already gone | Once deleted a needed tombstone | 0.12 | FIXED | A, B, D | ARenameThatLandsAfterItsRunLookedAway::test_late_rename_and_a_reread_replica_at_the_witness; APendingFileThatVanishesUnderAStaleListing::test_stale_listings_live_bodies | R35 L1, L2 |
| 17 | One cut download makes `status --repair` see a valid layer as invalid; a sweep adopts a live run's tombstone | Both once lost data | 0.12 | FIXED | D, A | RepairOfACutRead::test_a_cut_read_of_a_valid_layer_makes_repair_delete_it; TheSweepAndALiveRun::test_a_run_that_starts_after_the_decision_is_an_orphan_to_the_sweep | R36 L2, R1 |
| 18 | A lagging replica confirms a batched move that did not happen; or shows a numbered copy as spare when it is the only one | Put once exited 0 naming an absent object; the collector now deletes nothing | 0.12 | FIXED | D | TheBatchedPutIsProved::test_a_replica_from_before_the_quarantine_cannot_confirm_an_object; TheCollectorDeletesNothing::test_a_replica_from_after_the_run_file_cannot_make_it_delete_the_only_copy | R30 #1; R32 A1, R33 A9 |
| 19 | `sfblob delete` of a drive-like name (`+abs/e`) | Once deleted every file stored from that drive; refused now | 0.12 | FIXED | new: a name read as a whole tree | TheTopOfAPlace::test_delete_of_a_whole_drive_or_share_is_refused_and_a_posix_file_at_the_top_is_not_a_place | R27 Gemini C2 |
| 20 | A file reverted from the trash does not hash to its name | Once stayed as a tombstone and the next rescue named it unread; deleted again now | 0.12 | FIXED | D | TheTrash::test_a_reverted_file_that_does_not_hash_to_the_name_is_removed_again | R39 #2 |
| 21 | An object freed longer ago than the newest 10,000 trash items (every batched put adds one) | `get` says the bytes are gone; the owner can still restore them on the web | 0.12 | LIMIT | new: bounded search of the safety net | 012:blob/recover.py:123-126, :144; SFBLOB_GUIDE.md:193; no test of the bound | R30 open; R33_REST |
| 22 | A `put` that takes more than 24 hours | Stores nothing that counts, and another machine's housekeeping may free what it uploaded; the lease is never renewed | 0.12 | LIMIT | E | 012:SFBLOB_GUIDE.md:212; TheLongPut::test_an_upload_that_outlasts_the_lease_restarts_once_and_stores_without_uploading_again (the restart, not the limit) | R34 O8/B1 |
| 23 | More than max(5, 5%) late layers (killed or slow puts), or one late layer that is a parent | Freeing is refused for good: `status` only counts them, and the repair that removed them was taken out because it could switch off the copied-store guard | 0.12 | LIMIT | E | 012:blob/overlay.py:411-425; blob/cli_status.py:152-153; TheGuard::test_late_layers_a_restart_replaced_are_not_counted | R34 O C4; R39 #1 |
| 24 | Numbered copies `<sha> (N)` left by interrupted or two-machine batched puts | Never deleted by the tool; they use quota until removed on the web; one over 256 MiB that may be the only copy must be renamed by hand | 0.12 | LIMIT | C | 012:blob/overlay_gc.py:485-540; SFBLOB_GUIDE.md:159 | R30 11e; R33 A9; R39 #7 |
| 25 | A library with more than 100,000 commits inside the wait plus a week (large puts or deletes) | The history guard cannot read it through and frees nothing until the window passes | 0.12 | LIMIT | new: bounded read fails closed | 012:blob/overlay_hk.py:115-144; no test of the cap | R29 B (100,000 deletes); R28 P1 |
| 26 | Records written steadily while a housekeeping run re-reads after its renames | 3 tries with no pause (other proofs wait and retry 8 times); then the run ends dead and a later run adopts the tombstones. Nothing lost, nothing freed | 0.12 | LIMIT | new: liveness under writers | 012:blob/proof.py:17, :24-34; blob/overlay_gc.py:278-281; no test of this failure | R35 S2 |
| 27 | A run's reads use up its 120 s before the first rename (very large store, slow link) | Nothing is ever freed; a note says so | 0.12 | LIMIT | new: fixed time budget | 012:blob/overlay_hk.py:284-285; ARunTooShortForTheStore::test_it_does_not_promise_that_a_later_run_goes_on | R34 S-2; R35 S1 |
| 28 | A late or repeated delete of a superseded pack after the same bytes were uploaded again under that name | The delete is by content name and would remove the newer upload. Very narrow; not demonstrated | both | LIMIT | A, B | 010:git_remote_seafile/gc.py:499; 012:tests/test_delete_inventory.py `_delete_superseded` row ("residual") | R36 delete sweep (git side left unswept); the inventory built after it |

#### Not verified (leads; do not add as facts)

- **Unexplained possible loss:** Pro race probe, round 0 on `ce5337b`: puts exited 1 and files f3, f7, f8 wrong or missing after restore, `status --verify` 0. A rerun passed; never explained. (0.12; R34, Docker section.)
- R35 S1 as measured: work after the renames outruns the budget above about 75 ms a request. Batch delete was added since; the settle still lists folder by folder. Not measured. (0.12)
- "Already there" decided without a witness, so a lagging replica could skip an upload. (0.12; R34 O B2, listed as later.)
- Readers trust the writer's `expires` on layers and undo records (blob/overlay.py:167, :176); a wrong writer could make a late undo count. (0.12; R34 O A3.) Code confirmed, consequence not traced.
- A 429 outlasting the rename retry fails a large upload; a refused reused upload link ends batching. (0.12; R32 unchecked, R39 #9.)
- One `requests.Session` shared by threads in the client: no failure seen. (0.12; R34 G D17.)
- macOS names differing only in form or case can be put and not restored together; `put` of a path over 260 characters on Windows untried (guide says so). (0.12; R33_REST.)
- Cache and config files world-readable on POSIX: not checked. (0.12; R34 D18b.)
- A listing cache or proxy that ignores the nonce defeats the cache admission rule. Falls under the unsupported caching proxy (R20) for 0.10; (0.12; R30 open.)

#### Dropped after checking

- R38 R3 (push cleanup deleted unlisted names): fixed, covered by G1 and LIMITATIONS.
- R38 R4 (`_prune_empty_ref_parents`): covered by R14 / R15 for 0.10 (012 inventory marks it UNSAFE).
- R28 Opus 1, P1, 3.1; R30/R32 zip and ramp bugs; R33 A7, A8, A10, A11: fixed, mostly CLI or performance; not edge-catalogue material.
- R34 "lost last chunk holds a push for hours": fixed in 0.12 (commit a9967c5); the wait does not exist in 0.10.
- R29 layer over 16 MiB refused (about 320,000 files, blob/format_v1.py:25): a plain size limit.

---

### Part 3: from review triages 40 to 64

#### B. Open in 0.12 (paused work; must be ported or fixed when it resumes)

**Out of date:** the port of 2026-12-11 brought the 0.10 fixes over, and the "FIXED" rows of Part 4 are what was confirmed. These rows still carry their 2026-12-10 statuses; going through them row by row is on the plan.

B1-B9 are cases the catalogue marks as handled in 0.10 (or listed above) that the 0.12 tree does not have. All checked by reading 0.12 code.

| # | case (one line) | what happens today in 0.12 | line | status | root class | evidence (0.12 tree) | source |
|---|---|---|---|---|---|---|---|
| B1 | Branch `feature` pushed over `feature/...` | Ref written with `replace=True` and no folder check: the branches under it are deleted, push succeeds | 0.12 | LIMIT (data loss; R8) | C | `git_remote_seafile/helper.py:1495-1518`; no folder refusal in the file | FINDING_REF_FOLDER_REPLACE |
| B2 | Two pushes, one stalled past its lock | Plain overwrite, no conditional write: the other push is undone (R2, L9). HEAD also written `replace=True` | 0.12 | LIMIT (data loss) | A | `helper.py:1495-1518, 1625-1634` | MEASUREMENTS_MULTI_USER "Found in v0.10.13" 1; R60 #6 |
| B3 | Payload gc beside a snapshot run | Old marks design (`gc-pending.json`), delete in the same run after a ref re-read: the reproduced race loses the object | 0.12 | LIMIT (data loss) | A | `snapshot/payload_gc_run.py:84, 700-720`; `tests/test_delete_inventory.py:50` UNSAFE | DESIGN_PAYLOAD_GC_RACE section 1 |
| B4 | One flag accepts both expiry and a lost ref; a moved tag is not a loss | A scheduled keep job silently accepts a deleted branch; a pin moved forward is not noticed | 0.12 | LIMIT (data loss) | A | `payload_gc_run.py:297-305, 693` | R50 F4; R52 #1 |
| B5 | Graft file / replace refs narrow payload retention's history | Not scrubbed in the snapshot tool | 0.12 | LIMIT (data loss) | new: environment narrows the proof | no `GIT_NO_REPLACE_OBJECTS`/`GIT_GRAFT_FILE` in `snapshot/` or `git_util.py` | R56 follow-up |
| B6 | `--payload-view-replace` | Deletes any folder at that name: no marker, no directory id, no lock, no hash-name check (P1-P8) | 0.12 | LIMIT (data loss) | A | `snapshot/payload_view_run.py:145-160` | R64 #1, #2, #8, A, B, C |
| B7 | LFS repair deletes `<oid>` and copies by reply name; download checks size only; HEAD naming a deleted branch advertised | As before 0.10.16/0.10.18 | 0.12 | LIMIT | A / C | `lfs.py:134-184`; `lfs.py` `handle_download` has no hash; `snapshot/payload_upload.py:325-365`; `helper.py:727-733` | R64 #3; DESIGN_REPAIR_WITHOUT_DELETE; R54_R55 R1 |
| B8 | Snapshot capture fixes missing | Leading `/` stripped and no anchored (tool-found) excludes; no empty hooks path | 0.12 | LIMIT | H | `snapshot/stage.py:24-62`; no `hooksPath` in `snapshot/` | R54_R55 S2, S3 |
| B9 | Lock and git protocol fixes missing | A ticket is reaped on the local clock; lease uncapped; `unlock --force` runs the strict status check first; bare `option object-format` answered `unsupported` (R21) | 0.12 | LIMIT | E / J | `lock.py:316, 452-459, 1189-1196`; `helper.py:2152` | DESIGN_NO_SERVER_CLOCK; R49; ROOT_CLASSES E, J |

Cases specific to 0.12:

| case (one line) | what happens today | line | status | root class | evidence | source |
|---|---|---|---|---|---|---|
| A repeated or late ref delete removes a branch pushed since; the delete inventory still marks 8 sites UNSAFE | Pinned as an expected failure | 0.12 | LIMIT | A / B | `tests/test_hostile_remote.py:38-47` (`ARepeatedDelete::test_a_repeated_ref_delete_leaves_the_branch_pushed_since`); `tests/test_delete_inventory.py:33-52` | R43; R44 |
| A copied/re-synced sfblob store with few late layers, no `origin` record and no parent chain; or an in-place re-upload of at most 5 tips seen by a machine with no cache | The copied-store guard answers `free`; housekeeping can free objects still needed | 0.12 | LIMIT (data loss; reasoned residual, not reproduced by me) | new: timestamps are the proof and a copy resets them | `blob/overlay.py:413-425` (threshold `max(5, 5%)`) | R40 F1, "Left open" |
| A late layer cannot be told from valid litter | No remover exists; it stays and counts toward the refusal threshold unless its writer superseded it | 0.12 | LIMIT | B | `blob/overlay.py:417-425` | R40 first row, rule H deferred |
| A request repeated on the way can undo a rename or delete a reused name in the store | Accepted gap | 0.12 | LIMIT | A / B | THREAT_MODEL.md "Known gaps, accepted" | R43, R47 |

---

### Part 4: from the backlog and history

#### 3. 0.12 blob store: user-stated limits with no row (catalogue is 0.10 only)

| case | what happens today | line | status | root class | evidence | source |
|---|---|---|---|---|---|---|
| Store copied by upload or sync (timestamps lost) | Housekeeping refuses to free, but the guard misses a store with little history or a re-upload of only the newest records | 0.12 | LIMIT | E, G | `SFBLOB_GUIDE.md:200`; `blob/overlay.py:397-399` | SFBLOB_GUIDE; STATUS_until "late layers" |
| Server clock steps by more than the one-hour margin | Objects can be freed early (or late) | 0.12 | LIMIT | E | `SFBLOB_GUIDE.md` "Every deadline rests on the server's listed times"; `blob/overlay.py:25` | SFBLOB_GUIDE |
| One `put` longer than 24 h | Stores nothing that counts (says so); housekeeping elsewhere may free what it uploaded | 0.12 | LIMIT | E, A | `SFBLOB_GUIDE.md` "One put has 24 hours"; `blob/overlay.py:317-318` (late layer names nothing) | SFBLOB_GUIDE; triage R23 B6 |
| Safety net is the server's trash only; recovery reads the newest 10,000 deleted items | The library owner can empty it; older items are not found by the tool | 0.12 | LIMIT | A | `SFBLOB_GUIDE.md` "Known limits" | SFBLOB_GUIDE; triage R25 A2/A3 |
| Blob cache on FAT32 (atime has one-day granularity) | Eviction order and the 60 s grace use `st_atime`; a just-admitted file can be evicted while a caller holds its path | 0.12 | LIMIT | H | `blob/cache.py:30, 350, 388-391` | IMPL_REVIEW_TRIAGE_R6 D-2 |
| `sfblob`'s old-style `gc` on an overlay store while the check "is this an overlay store?" fails once | The refusal is skipped; the command goes on against the same store | 0.12 | FIXED 2026-12-11 (f1e38a8): gc does not run when it cannot look | A | `blob/sfblob.py` `_overlay_store_refusal` | port of the quiet-failure guard, 2026-12-11 |
| `sfblob put`: the read-back proves wrong bytes under the hash name, and deletes the file | Another writer's put that has just counted it present (or just repaired it) loses it | 0.12 | FIXED 2026-12-11 (ad7f31c): read back under the temporary name, before it gets the hash name; no delete is left | A | `blob/store.py` `_drop_object` | review of the port, finding 1 |
| The delete inventory does not scan `blob/`, nor `move_entries`, `copy_entries`, the revert request, `upload_parts` or `set_history_limit` | About 25 deletes, renames and overwrites have no reviewed verdict | 0.12 | FIXED 2026-12-11 (fd9a34d) | I | `tests/test_delete_inventory.py` | review of the port, finding 2 |
| A chunk stored wrong makes a push or gc delete the final pack names it sent (0.10 deletes nothing there) | A reply does not prove whose file the name holds | 0.12 | FIXED 2026-12-11 (ad7f31c): only a name a fresh listing shows at another size is deleted | A, B | `helper.py` `_upload_push_pack_once`; `gc.py` `_upload_new_packs` | review of the port, finding 3 |
| 0.10.21 and 0.10.22 fixes are not in 0.12 (undated-object and lost-record notes, vault lock machine token, `repair --dry-run`, case pairs, restore resume) | As before those releases | 0.12 | FIXED 2026-12-11 (ada3359 and the four commits after it) | J | `snapshot/lock.py`, `snapshot/payload_gc_run.py` | review of the port, finding 4 |
| `sfblob put` repairing a damaged object skips the fresh listing and the optional read-back, and reports "uploaded" when another writer repaired it; low scratch space ends it with an uncaught error | Cosmetic and a traceback | 0.12 | PARTLY FIXED 2026-12-11 (ad7f31c): read back over http, low scratch space is a plain error. Still says "uploaded" when another writer repaired it | I | `blob/store.py` `put`; `blob/cli.py` | review of the port, finding 5 |
| 0.12 help and messages name `--payload-gc` and `--restore`, which are subcommands there | Misleading text | 0.12 | FIXED 2026-12-11 (`351bd2e`) | L | `snapshot/payload_gc_run.py` help strings; `snapshot/remote_ops.py` | review of the port, finding 6 |
| Payload gc stops on SFConflict ref copies but not on numbered ones (`snapshot (1)`) | A snapshot reachable only from a numbered copy looks unused (set aside first, deleted a grace period later) | 0.10, 0.12 | FIXED in 0.12 2026-12-11 (f1e38a8); OPEN in 0.10 | A | `payload_gc_run.py` `_refs_the_helper_cannot_see`; `prune.py` uses `numbered_too=True` | review of the port, finding 7 |
| An `undo` record that is re-listed late (a re-upload or sync of that one file) is ignored by readings | Fixed 2026-12-11 for freeing: every undo keeps. `ls` and `get` still hide the file (the undo is late), so it is kept and not shown; running `undo` again within the window shows it | 0.12 | FIXED (was data loss) | E | `blob/overlay.py` `_undos_by_record(keeping=True)`; `test_overlay_cli_delete.AnUndoListedLate` | design review 2026-12-11 |
| A layer file re-listed late (a re-upload or sync of that one file) | Found by review and reproduced 2026-12-11: `free` removed at once everything only that layer named, with no delete. Fixed: a late layer keeps, unless its own writer replaced it | 0.12 | FIXED (was data loss) | E | `blob/overlay.py` `replaced_layers`; `test_overlay_cli_delete.ALayerListedLate` | review 2026-12-11 |
| What a late layer or late undo keeps can never be freed or shown | `status` says how many such records there are. No command removes them or shows their files | 0.12 | LIMIT (space held; needs a removal by id, with a design review) | E | `blob/cli_status.py` `late_kept` | 2026-12-11 |
| `sfblob put` said "already there" from the stored names without looking for the objects | An object gone from the server was never uploaded again | 0.12 | FIXED 2026-12-11 (e9c707e) | D | `blob/cli_put.py` | edge-case verification 2026-12-11 |
| A restore that skipped a large file for its name ended "complete" or "verified byte-exact" | False success | 0.10, 0.12 | FIXED 2026-12-11 (0.12; 0.10 on fix/v01023, EDGE_CASES P45) | I | `snapshot/payload_restore.py` | review of the day's changes |
| `tools/guard_mutations.py`: three rows match nothing (rows 10, 21, 25) and one mutation survives (row 71, a restore listing each folder once) | Those guards are not mutation-checked | 0.12 | OPEN (test gap, older than 2026-12-11) | I | run of 2026-12-11 | review of the day's changes |
