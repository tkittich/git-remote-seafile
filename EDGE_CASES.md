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
| G11 | The aside folder restored together with its old record, or a v0.10.13 or 0.10.14 machine pruned in between | A pack with an old time and no "seen" time is due on the next `gc --prune` | LIMIT | none |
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
| P17 | `--exclude /private`, meant as the top-level folder only | The leading `/` is ignored and every `private` at any depth is left out. Kept on purpose (narrowing it would start uploading what is left out today); from 0.10.21 a note names the deeper folders | LIMIT | `test_snapshot_capture::ExcludeAnchorTests::test_only_a_directory_the_tool_found_is_anchored`; `test_snapshot_capture::ExcludeAnchorTests::test_a_slash_pattern_that_reaches_deeper_is_said` |
| P18 | `--default-excludes` on a source that is not itself a git repository | `node_modules`, `.venv`, `__pycache__` and the like are dropped by name, hand-written files in them too. Every run lists what it left out, by folder | LIMIT | none |
| P19 | A source that mixes case-sensitive and case-folding folders (a WSL folder, Windows' per-folder flag) | A folder listing two names that differ only in case makes the vault keep names apart by case, and the run says so. Before, one file of the pair was left out with exit 0 | FIXED (0.10.21) | `test_snapshot_capture::CasePairTests::test_both_files_of_a_pair_are_recorded_and_it_is_said`; `test_snapshot_capture::CasePairTests::test_a_pair_is_found_and_reported_whatever_the_disk`; `test_snapshot_capture::CasePairTests::test_a_rename_by_case_elsewhere_leaves_one_spelling` |
| P20 | Writes through a memory-mapped view on Windows (numpy memmap, SQLite, LMDB) | Size and times do not change, so the snapshot keeps the old bytes. `--payload-rehash` or `--rebuild-index` finds them | LIMIT | none (documented in PAYLOAD.md) |
| P21 | A volume with no change time (FAT, exFAT, some shares), and a same-size rewrite that keeps the old time | Trusted from the cache once older than the one-hour margin | LIMIT | `test_snapshot_payload::PayloadBasicsTests::test_a_volume_with_no_change_time_gets_the_hour_margin` |
| P22 | What a snapshot never holds: empty folders, a nested repository's own `.git`, what is behind a Windows junction, folder times | Junctions are warned about; the rest is documented | LIMIT | `test_snapshot_tool::SnapshotGuardTests::test_paths_behind_a_junction_are_left_out_and_reported` |
| P23 | A file that is always being written | The run fails with git's message and makes no snapshot | GUARD | `test_snapshot_tool::ChangedWhileReadTests::test_a_file_that_keeps_changing_fails_with_gits_message` |
| P24 | `--payload-skip-changing`, then `--payload-keep` with deletion | A file that was always skipped can lose its only stored version; the run names it and needs `--payload-accept-loss` | LIMIT | `test_snapshot_payload::PayloadRememberVerifyViewAndClockTests::test_payload_keep_names_the_paths_whose_last_stored_version_goes` |
| P25 | Objects uploaded but not pushed for longer than the grace period (a machine offline, a very slow push, or the vault pushed with plain `git push`) | A delete run elsewhere sets them aside and later deletes them; if the file changed meanwhile that version is gone | LIMIT | none (assumption A6 in PAYLOAD.md) |
| P26 | Two delete runs at once, a branch made and lost between two runs, or `payload/gc-seen.json` removed | The check for lost history does not fire and that history's objects can be set aside | LIMIT | `test_snapshot_payload::PayloadRetentionTests::test_a_listed_fence_baseline_the_file_host_will_not_serve_is_not_a_first_run` (the case that is caught) |
| P27 | The new time stamp of a payload gc run file is answered success and not stored | Not noticed: the grace period counts from the start of the run | LIMIT | none (listed unchecked in `test_write_sites`) |
| P28 | Two machines or containers with the same host name sharing one vault | The lock also records the machine (and on Linux the container's process space); a holder from elsewhere is never taken for dead, and the message says to delete the file if it is. A container restarted after a killed run needs that once. macOS has no such id, so there the host name still decides | FIXED (0.10.21) | `test_snapshot_tool::StaleLockTests::test_a_lock_from_another_machine_with_this_host_name_is_not_reclaimed`; `test_snapshot_tool::StaleLockTests::test_a_dead_run_of_this_machine_is_still_reclaimed` |
| P29 | A restore that fails part way | Cannot be continued: delete the partial folder and start again | LIMIT | none (needs a design) |
| P30 | A restored folder snapshotted again | Refused, with how to go on | GUARD | `test_snapshot_tool::CodeRemoteRefusalTests::test_a_restored_folder_is_told_how_to_go_on_and_not_to_lift_the_guard` |
| P31 | A run killed while staging | Leaves `.git/index.lock`; every later run fails and says which file to delete | GUARD | `test_snapshot_tool::StaleGitLockHintTests::test_a_leftover_index_lock_is_explained_not_just_quoted` |
| P32 | Unused Git LFS objects, leftovers of killed uploads, old snapshot history | Nothing removes them; the library only grows | LIMIT | none (there is no LFS collector) |
| P33 | A snapshot lands while a payload delete run is deciding | Nothing is lost: objects are set aside first | FIXED (0.10.10) | `test_snapshot_payload::PayloadRetentionTests::test_a_snapshot_that_lands_while_gc_is_deciding_loses_nothing` |
| P34 | The machine's global git config or hooks (`core.ignoreStat`, `pre-push`) | Do not reach the vault; `ignoreStat` used to freeze files for good | FIXED (0.10.12) | `test_snapshot_capture::MachineGitConfigTests::test_a_global_hook_and_ignore_stat_do_not_reach_the_vault` |
| P35 | A graft file or replace ref in the environment | Ignored: it would narrow the history that deletes are decided from | FIXED (0.10.12) | `test_e2e_prune::PruneTests::test_a_graft_file_and_replace_refs_in_the_environment_change_nothing` |
| P36 | The remote's default branch was deleted | Restore still works | FIXED (0.10.12) | `test_snapshot_capture::RestoreTests::test_a_deleted_default_branch_does_not_stop_a_restore` |
| P37 | A file that cannot be examined (its folder lost the search bit) | Reported as unreadable; it used to leave the snapshot as deleted | FIXED (0.10.12) | `test_snapshot_capture::CaptureTests::test_a_file_that_cannot_be_stat_ed_is_not_taken_for_deleted` |
| P38 | Offline snapshots (`--no-push`) followed by one failed push | Kept; the retry used to drop them | FIXED | `test_snapshot_tool::PushRaceTests::test_offline_snapshots_survive_a_push_that_fails_once` |

## 7. Commands

| ID | Case | What happens | Class | Tests and evidence |
|---|---|---|---|---|
| C1 | `check-auth` answered 200 with something that is not an account (a proxy, a login page, `{}`) | An error, not "authenticated" | FIXED (0.10.16) | `test_cli::TestCLICheckAuth::test_check_auth_with_an_object_that_names_no_account_is_an_error` |
| C2 | `desktop-url` of a library's top folder | The URL means the library's default folder `/git-repo`; a note says so; a library with no recorded server uses the default account's and says so | GUARD | `test_cli::TestCLICheckAuth::test_desktop_url_of_a_library_top_folder_says_what_the_url_means` |
| C3 | `repair` of a truncated pack | Names the pack and says to delete it and its `.idx` by hand; after that it rebuilds from a full clone. It never deletes a damaged pack itself | GUARD | `test_repair`; probe `doctor_repair.py` (Pro) |
| C4 | `repair` when the repository and the temporary folder are on different drives | Works | FIXED (0.10.15) | `test_repair` |
| C5 | `doctor` and `check-safety` with the safety checks switched off | Say so instead of saying the checks passed | FIXED (0.10.15) | `test_r61_commands` |
| C6 | `login` with an unreadable credentials file | Keeps the file | FIXED (0.10.15) | `test_login` |
| C7 | `set-head` whose write the server answers with success and does not apply | The command reads HEAD back and fails | GUARD | `test_cli::TestCLISetHeadAndLFSTransfer::test_cli_set_head_fails_when_the_write_does_not_read_back` |
| C8 | `repair` of a URL with no branch or tag (a mistyped path) | Exits 1 and says nothing was checked | FIXED (0.10.20) | `test_quiet_failures::FailuresThatUsedToBeSilentTests::test_a_repair_that_found_no_refs_does_not_say_all_is_well` |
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
| E6 | A branch or tag with non-ASCII characters where Python's file system encoding is ASCII (the C locale with UTF-8 mode and locale coercion off) | The push is rejected with an `'ascii' codec can't encode` error; nothing is changed. Listing and fetching work | LIMIT | none: the test class that needs such a name is skipped there |
| E7 | A restored executable | Gets the execute bit for user, group and others, whatever the umask | LIMIT | none |

## 9. What is not covered, and why

- A real wide-area network, two physical machines on separate networks, a proxy that retries or buffers, a cluster: none is reproduced. The drills use separate home directories, separate working folders and an injected slow or lossy link on one machine.
- A request that arrives very late (minutes to an hour): the server sets no deadline; reproduced only by the stall drill and the stub's `upload_lost_answer` fault.
- The server's rate limit under many real users.
- Large repositories: the maintainer's large vault is used for restore drills, not for races.

## 10. Adding to this page

When a review, a drill or a user report finds a case: add a row with the next ID of its section, say what happens and which class it is, and name the test (a unit or stub test if one can show it; otherwise a drill or probe, or `none` and why). `tests/test_edge_cases.py` checks that every `<module>::<Class>::<test>` named here exists.
