# Threat model of the `sfblob` store (0.12)

What is defended, against whom, and which test holds each defence.  `tests/test_threat_model.py` fails when a test named here no longer exists.  Credentials and transport are in
[SECURITY.md](SECURITY.md); the git remote helper is in [DESIGN.md](DESIGN.md) section 6.

**Worth protecting:** the files a person put (they must come back exact, and nothing needed may be freed), the files already on that person's machine (`get` writes only where asked),
and the account token (it opens every library of the account).

**Not defended:** someone who can write to the library can delete or replace anything in it (the library's history is the way back); a server administrator reads everything (nothing is
encrypted by this tool); another program running as the same user.

| # | Threat | Defence | Held by |
|---|---|---|---|
| 1 | A stored name writes outside the destination | every component checked, the join and the real path checked | `test_a_stored_d_colon_cannot_escape_the_destination`, `test_a_link_that_leaves_the_destination_is_caught_at_write_time` |
| 2 | A link or junction on this machine redirects a write | folders made one level at a time, links refused | `test_a_folder_symlinked_out_of_home_is_never_written_through`, `test_admit_never_chmods_what_a_link_at_the_name_points_to` |
| 3 | A stored name or a server reply drives the terminal | control characters refused in stored names; escaped (all but tab and newline) in output lines, notes and errors | `test_control_characters_never_reach_the_terminal`, `test_a_servers_reply_is_one_printable_capped_line_without_secrets` |
| 4 | A crafted record crashes the reader or fills memory | one validator, size limits on every download and on inflation | `test_nothing_but_a_format_error_comes_out_and_what_is_accepted_can_be_used`, `test_a_gzip_bomb_is_refused`, `test_every_download_of_a_whole_file_passes_max_bytes` |
| 5 | Wrong bytes are handed back | every object is hashed against its name; `status --verify --deep` | `test_a_deep_verify_finds_bytes_that_do_not_hash`, `test_a_symlink_under_an_object_name_is_never_served` |
| 6 | A failed download destroys the file it was to replace | replaced only after the new one is proved | `test_overwrite_keeps_the_local_file_when_the_download_fails` |
| 7 | A link from the server takes the token elsewhere | the token is sent only under the server's own address | `test_a_semicolon_in_the_last_segment_is_outside`, `test_a_token_without_a_server_is_not_sent_to_whatever_host_the_url_names` |
| 8 | A command that should only look changes the store | the client sends nothing that writes in a dry run or on a read-only share | `test_a_dry_run_writes_nothing`, `test_a_read_only_share_refuses_every_write_with_the_reason_before_anything_is_sent` |

**Known gaps, accepted:** names may hold characters that only look like others (bidirectional marks, look-alike letters); a request repeated on the way can undo a rename or delete a
reused name (no server delete is conditional).
