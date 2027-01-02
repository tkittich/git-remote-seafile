# Architecture: where things are and how they connect

This page is for whoever changes the code. It says which parts there are, which function to use for a common job, and which rules several modules rely on. What the program promises is in [DESIGN.md](DESIGN.md); how to work on it is in [AGENTS.md](AGENTS.md).

`tests/test_architecture.py` holds this page to the code: a module without a description, a function that is gone, a module that starts to rely on a shared rule, or a new tangle of imports fails there.

## 1. The parts

```text
   git push / fetch        git seafile-snapshot          sfblob
         |                         |                       |
      helper, cli            snapshot/cli          blob/overlay_cli
         |                         |                       |
   push2  remote2          stage, payload_*         overlay_put, overlay_ops
   gc2  repair2            restore_run              overlay_hk, overlay_gc
   upgrade2  doctor2               |                overlay (the rules, no server)
         |                         |                       |
         +------ repolog, lists2, payload2          store, names, freshness
                           |                               |
                           +--- listing, client -----------+
                                        |
                                 the Seafile server
```

| Part | What it is responsible for |
| :--- | :--- |
| The helper | git's remote-helper protocol, and the commands of `git-remote-seafile` |
| The log | what a repository holds: `repolog` (entries), `lists2` (lists), `payload2` (large files). Every change of these goes through it; Git LFS files (`lfs`) are stored beside it |
| The snapshot tool | captures a whole folder into a second repository, the vault, and pushes that through the helper; large files go beside it, under the same log |
| The file store | `sfblob`: layers of files with their own records. It shares the client and helper functions with the others, and no stored format |
| The client | every request to the server, and what an answer means |

**Which part may use which.** The helper, the log and the client are below the other two. The snapshot tool and the file store use them freely. What still goes the other way, or between the snapshot tool and the file store, is listed in `tests/test_architecture.py` (`CROSSINGS`); that list only gets shorter. A function that two parts need belongs in the lowest part.

No two modules import each other while they are being loaded. Inside functions some do, and one group of modules all reach each other that way. The test holds the size of each such group, and it only goes down.

## 2. Look here first

Before writing a helper, look for the job here. Each of these exists because doing it by hand went wrong at least once.

| The job | Use | Note |
| :--- | :--- | :--- |
| List a folder of the library | `listing.entries_of` | `client.list_dir` answers the same; never read a failure as an empty folder |
| Read one file that may not be there | `listing.file_of`, `listing.judged` | a 404 alone does not say "not there" |
| Ask whether a file of any size is the object its name says | `listing.holds_the_object` | "damaged" only when two downloads agree; never by `hash_of` alone |
| Compare two files of the library without reading them | `listing.same_file` | sizes alone are not enough |
| Read or change what a repository holds | `repolog.read_head`, `repolog.writer_head`, `repolog.commit` | never write below `log/` otherwise |
| Read or write an index or a retired list | `lists2.read_list`, `lists2.write_lists` | |
| Copy inside the library to an unused name | `freshcopy.copy_to_fresh_names` | |
| Copy a whole folder before a change | `backup.copy` | |
| Know a copy the server numbered | `numbering.original_of`, `numbering.is_numbered_copy` | |
| Test whether the server keeps write-once names | `servertest.write_once_problem` | |
| Run git from the helper or the log commands | `git_util.run_git`, `git_util.run_git_checked` | |
| Run git from the snapshot tool | `snapshot.gitrun.git` | |
| Start any other program | `children.run`, `children.Child` | they end what the child started too |
| Split git's output into lines | `git_util.lines` | `splitlines` also breaks at characters a name may hold |
| Replace a file of ours on this machine | `git_util.write_atomic` | |
| Remove a folder of ours | `git_util.remove_tree` | git's files are read-only on Windows |
| Recognise a link or a junction | `git_util.leads_elsewhere` | `is_symlink` misses junctions |
| Put a fetched file in place | `fileplace.place_new` | |
| Open a long path on Windows | `winpaths.extended_path` | |
| Do many things at once | `climb.run_climbing`, `climb.run_ramped` | never a fixed number of workers |
| Say something and end with the right exit code | `report.CommandReport` | the file store: `blob.cli_common.Printer` |
| Print a stored name or a server's words | `report.shown` | they can hold control characters |
| Print a size | `units.format_bytes` | |
| Say what a long wait is for | `still.doing`, `still.many`, `still.pause` | |
| Take an address apart, or print one | `url.parse_seafile_url`, `url.mask_url` | an address can hold a password |
| Open a repository from the snapshot tool | `snapshot.payload_upload.open_repository` | |
| Open a store, and ask whether it may be written | `blob.overlay_session.open_session`, `blob.overlay_session.require_write` | |
| Find where this machine keeps settings and caches | `appdirs.config_dir`, `appdirs.cache_dir` | |

## 3. Rules that several modules rely on

Most bugs found before 0.12 were not inside one module: one module changed a rule and another still went by the old one. Each rule here names the functions that carry it and every module that uses them.

**Before you change one of these functions, or what the server holds behind it, read every module in its list. When a module starts to use one, read the rule, then add the module.** `python tools/module_map.py --users repolog.commit` prints the list for any function.

### 3.1 Which copy of a large file counts

A large file of a repository can be stored more than once: under several names an index lists, on a retired list, and as a copy a stopped run left. Only a name that an index of the newest entry lists is in use, and even that copy can be damaged while another one is whole. Whoever fetches, checks, deletes, lists or converts large files asks which copies there are and which one is whole; no command may take the first name for the file.

- **Asked through:** `payload2.read_listing`, `payload2.has_whole_copy`, `payload2.find_whole_copies`, `snapshot.payload_restore.live_paths`, `snapshot.payload_restore.candidate_paths`, `listing.same_file`
- **Used by:** `gc2`, `payload2`, `push2`, `repair2`, `snapshot.payload_gc_run`, `snapshot.payload_upload`, `upgrade2`
- **Held by:** `tests/test_snapshot_review2.py`, `tests/test_upgrade2.py`, `tests/test_payload2.py`

### 3.2 "Cannot tell" is never "absent"

A listing or a read that fails is an error. "Not there" is said only when the folder above answers and does not list the name. A file that is listed and cannot be read is a third answer, not one of the other two.

- **Asked through:** `listing.entries_of`, `listing.file_of`, `listing.judged`, `listing.holds_the_object`, `listing.folder_entries`, `listing.folder_is_there`, `listing.probe_folder`, `listing.probe_file`. A read that asks once has its reason in `tests/test_server_reads.py`; a file on this computer, and each use of its clock, in `tests/test_local_reads.py`
- **Used by:** `backup`, `blob.cli_status`, `blob.overlay_gc`, `blob.overlay_put`, `blob.recover`, `blob.store`, `cli`, `client_dirs`, `diagnose`, `doctor2`, `fence2`, `freshcopy`, `gc2`, `helper`, `leftovers`, `lfs`, `lists2`, `payload2`, `repair2`, `repolog`, `snapshot.payload_gc_run`, `snapshot.payload_guards`, `snapshot.payload_restore`, `upgrade2`
- **Held by:** `tests/test_failure_sweep.py`, `tests/test_git_failures.py`, `tests/test_store_names_and_readers.py`

### 3.3 The newest log entry is the state

Refs, packs, indexes and lists are what the newest entry of `log/` says, never what a folder happens to hold. A writer reads it with `writer_head`, which refuses a repository of a later version, and changes it only through `commit`, which applies the change again when another writer came first. So a `change` judges the state it is given, not the one read before.

- **Asked through:** `repolog.writer_head`, `repolog.commit`
- **Used by:** `cli`, `gc2`, `lfs`, `payload2`, `push2`, `remote2`, `repair2`, `snapshot.payload_gc_run`, `snapshot.payload_upload`, `upgrade2`
- **Held by:** `tests/test_commit_callers.py`, `tests/test_repolog.py`

### 3.4 A missing file is judged again on the newest entry

Between reading the log and looking for a file it names, another machine can have replaced both. Before a pack or a list is called missing or damaged, the log is read again.

- **Asked through:** `repolog.settled`, `repolog.require_nothing_gone`
- **Used by:** `doctor2`, `gc2`, `payload2`, `remote2`, `repair2`, `upgrade2`
- **Held by:** `tests/test_repolog.py`, `tests/test_gc2.py`

### 3.5 Nothing is deleted while an older version's work waits

A 0.10 or 0.11 program can still write into the old folders. Until `upgrade` has taken that in, no command knows what is unused, so none deletes.

- **Asked through:** `fence2.require_nothing_waiting`, `fence2.strays`
- **Used by:** `doctor2`, `gc2`, `push2`, `snapshot.payload_gc_run`, `upgrade2`
- **Held by:** `tests/test_fence2.py`, `tests/test_delete_inventory.py`

### 3.6 A name is used once, and an old name can be swept

Packs, large files and lists get names that hold the log number their writer started from. `gc` raises a floor and sweeps unnamed uploads below it, so an entry never names a file that started below the floor, however whole the file is.

- **Asked through:** `repolog.packs_below_floor`, `payload2.parse_name`, `payload2.object_name`
- **Used by:** `gc2`, `leftovers`, `push2`, `repair2`, `snapshot.payload_cli`, `snapshot.payload_gc_run`, `snapshot.payload_upload`, `upgrade2`
- **Held by:** `tests/test_gc2.py`, `tests/test_payload2.py`

### 3.7 A list file counts only with its hash

What an index or a retired list says is believed only when its bytes match the hash the log records. One that does not is an error for the reader and work for `repair`, never an empty list.

- **Asked through:** `lists2.read_list`, `lists2.read_body`
- **Used by:** `gc2`, `payload2`, `repair2`, `snapshot.payload_gc_run`, `snapshot.payload_upload`, `upgrade2`
- **Held by:** `tests/test_gc2.py`, `tests/test_repair2.py`

### 3.8 The server numbers a name that is taken

Two uploads of one name leave `name` and `name (1)`. Code that looks for a file of ours knows both spellings and asks here how the number is written.

- **Asked through:** `numbering.original_of`, `numbering.is_numbered_copy`, `numbering.copy_pattern`
- **Used by:** `blob.overlay_put`, `client`, `client_base`, `fence2`, `gc2`, `leftovers`, `refs`, `repair2`, `repolog`, `servertest`
- **Held by:** `tests/test_fence2.py`, `tests/test_blob_pieces.py`

### 3.9 A later version's file is not a damaged one

What a later version wrote is refused with "upgrade this tool". It is never repaired, set aside or read as damage.

- **Asked through:** `later.compression`, `later.asks_for_newer`
- **Used by:** `blob.format_v1`, `lists2`, `payload2`, `repolog`, `snapshot.payload_guards`
- **Held by:** `tests/test_later_versions.py`, `tests/test_newer_is_read_only.py`

### 3.10 An error is judged by its type and status

Which exit code, advice or second try an error gets follows from its type and its HTTP status. Its words are for the person and get reworded.

- **Asked through:** `client_base.status_of`, `blob.store.lost_connection`
- **Used by:** `blob.cli_status`, `blob.overlay_cli`, `blob.overlay_ops`, `blob.store_base`, `client`, `climb`, `diagnose`, `safety`, `snapshot.payload_restore`
- **Held by:** `tests/test_error_text_sites.py`, `tests/test_overlay_boundary.py`

### 3.11 `sfblob` decides from a proved reading

A replica can answer with an old listing. What frees, hides or brings back is decided only from folders reached through one root that shows what this run wrote; when that cannot be shown, the reading is taken again in one place.

- **Asked through:** `blob.overlay_put.OverlayWriter.read_proved`, `blob.proof.again`
- **Used by:** `blob.cli_setup`, `blob.overlay_gc`, `blob.overlay_hk`, `blob.overlay_ops`, `blob.overlay_put`
- **Held by:** `tests/test_proof_boundary.py`, `tests/test_proof_model.py`

### 3.12 One keep set and one view in `sfblob`

Which objects stay, and until when, is `Store.fates`. Which files a person sees is `Store.view_entries`. Nothing works either out a second way, and a command that changes what is seen compares with the view it showed the person.

- **Asked through:** `blob.overlay.Store.fates`, `blob.overlay.Store.view_entries`
- **Used by:** `blob.cli_put`, `blob.cli_setup`, `blob.cli_status`, `blob.overlay_hk`, `blob.overlay_migrate`, `blob.overlay_ops`
- **Held by:** `tests/test_overlay_delete_beside_others.py`, `tests/test_pending_model.py`

### 3.13 Placing a file never replaces one

A fetched file gets its name in one act that refuses a name that is taken. Looking first and writing afterwards leaves a gap in which a person's file can appear.

- **Asked through:** `fileplace.place_new`
- **Used by:** `blob.store`, `snapshot.payload_restore`
- **Held by:** `tests/test_blob_pieces.py`, `tests/test_snapshot_payload.py`

### 3.14 Windows ends a plain path at 260 characters

A path below a folder the person chose can be longer. It is opened through the long form, or the file is taken for missing.

- **Asked through:** `winpaths.extended_path`, `winpaths.to_extended`, `snapshot.payload_restore.extended_path`, `blob.names.long_path`
- **Used by:** `blob.cli_put`, `blob.cli_read`, `blob.hashcache`, `blob.names`, `git_util`, `object_repair`, `snapshot.cli_checks`, `snapshot.embedded`, `snapshot.first_run`, `snapshot.fsutil`, `snapshot.mtimes`, `snapshot.payload_cli`, `snapshot.payload_guards`, `snapshot.payload_manifest`, `snapshot.payload_restore`, `snapshot.payload_upload`, `snapshot.placement`, `snapshot.prewrite`, `snapshot.profile`, `snapshot.restore_names`, `snapshot.restore_run`, `snapshot.stage`, `snapshot.status`, `snapshot.vault_store`
- **Held by:** `tests/test_snapshot_walk_long.py`, `tests/test_sfblob_paths.py`

## 4. Every module

Made from the code. The description is the first sentence of the module's docstring; change it there, then run `python tools/module_map.py --write`.

<!-- module index: made by tools/module_map.py --write -->

### The helper, the log and the server (`git_remote_seafile/`)

| Module | What it does | Uses |
| :--- | :--- | :--- |
| `__init__` | git-remote-seafile - Transparent Git remote helper for Seafile servers | - |
| `__main__` | Entry point when invoked via python -m git_remote_seafile | cli |
| `appdirs` | Where this machine keeps what it needs, in one place for every tool (the blob commands, the helper, the snapshot tool) | git_util |
| `backup` | A copy of a folder as it was, made inside the library before a change the tool cannot take back (`upgrade`, `sfblob upgrade`) | client, listing, repolog |
| `children` | Child processes: the one place that starts one, waits for it and stops it, with whatever it started itself | still |
| `cli` | Entry point for git-remote-seafile | __init__, backup, client, config, diagnose, doctor2, fence2, gc2, git_util, helper, lfs, lfs_setup, library_setup, listing, login, remote2, repair2, repolog, report, safety, servertest, settings_report, snapshot.cli, upgrade2, upgrade_all, url, utf8_mode |
| `client` | Seafile Web API v2.1 client for git-remote-seafile | client_base, client_credentials, client_dirs, client_files, climb, git_util, numbering, report, seafile_paths, still, url |
| `client_base` | the errors and the small pure helpers of the Seafile API client (split out of client.py, unchanged) | numbering |
| `client_credentials` | Where the token and the server come from: environment, config file, git credential store, the desktop client's accounts | client, client_base, client_host, gitcred, sqlite_read, url |
| `client_dirs` | Directories: listing, folder ids, making folders, and what the server does with a name that is taken | client, client_base, client_host, listing |
| `client_files` | Operations on files and libraries: rename, copy, move, delete, zip downloads, history limits | client, client_base, client_host, still |
| `client_host` | Typing only: what the parts of `SeafileClient` (the mixins in `client_credentials`, `client_dirs` and `client_files`) find on `self` | - |
| `climb` | The search for how much to run at once: more workers while that pays, fewer when it does not or when the server pushes back | client_base, still |
| `config` | Git and environment configuration resolution for git-remote-seafile | git_util, url |
| `diagnose` | Server-side checks behind `git-remote-seafile doctor <url>`, and how a refused upload is read | client_base, listing, refs |
| `doctor2` | `doctor` for a repository in format 2: read-only checks of the log and of what it names | client, client_base, fence2, leftovers, listing, lists2, payload2, remote2, repolog, report |
| `excludes` | Shared exclude-pattern types and matcher used by both the snapshot tool and `sfblob` | - |
| `fence2` | What keeps older versions of this tool out of a repository in format 2 | client, client_base, listing, numbering, packs, refs, repolog |
| `filelock` | Non-blocking exclusive file locks for cross-process coordination on the local machine | - |
| `fileplace` | Atomic no-replace file placement so a downloaded file never overwrites an existing one | - |
| `freshcopy` | Copy files inside a library to names nobody has used (one place for what `payload2` and `upgrade2` both did) | client, listing |
| `gc2` | `gc` for a repository in format 2: forget what is old enough, sweep uploads nobody named, merge small packs | client, client_base, fence2, git_util, leftovers, listing, lists2, numbering, payload2, push2, remote2, repolog, scratch, upgrade2 |
| `git_util` | Git subprocess utilities for git-remote-seafile | children, winpaths |
| `gitcred` | the `git credential` fallback | children, url |
| `helper` | Git remote helper protocol implementation for Seafile | client, config, fence2, git_util, listing, packs, push2, refs, remote2, repolog, report, safety, still, url |
| `later` | What says that a file was written by a later version of this program: asked before anything calls such a file damaged, or takes it for one this version understands | __init__ |
| `leftovers` | What a stopped command left in a repository's folder, and the packfiles and large files in it: the one place that `repair`, `gc` and `doctor` ask | client, listing, numbering, packs, payload2 |
| `lfs` | Git LFS Custom Transfer Agent protocol implementation for Seafile | client, doctor2, git_util, listing, repolog |
| `lfs_setup` | `git-remote-seafile lfs-setup`: point Git LFS at Seafile in this repository | git_util, report, url |
| `library_setup` | the one-time library chores `doctor` can do for you | client |
| `listing` | A directory listing with the folder's own id: what a freshness proof is made of | client_base |
| `lists2` | List files of repository format 2: a name used once, holding names | client, git_util, later, listing, refs, repolog |
| `login` | `git-remote-seafile login`: trade a password for an API token and keep the token | git_util, gitcred, report, url |
| `numbering` | How Seafile numbers a name that is taken: the number goes before the last dot of the leaf, `a.txt` -> `a (1).txt`, `.seafile-store` -> ` (1).seafile-store`, `a` -> `a (1)`, and again while that name is taken too | - |
| `object_repair` | Shared commit-by-rename and in-place repair of content-addressed objects (used by payload and `sfblob`) | client, climb, git_util, units, winpaths |
| `packs` | Packfile transfer, verification and staging for git-remote-seafile | client, git_util |
| `payload2` | Large files (snapshot payload) in repository format 2 | client, freshcopy, later, listing, lists2, repolog, report, winpaths |
| `push2` | A push to a repository in format 2: the pack goes up under a name used once, and one log entry moves the refs | client, config, diagnose, doctor2, fence2, git_util, listing, payload2, refs, remote2, repolog, servertest, units |
| `quota` | Account storage quota lookup shared across commands | - |
| `refs` | Recursive discovery of the remote ref namespace on Seafile | client, numbering |
| `remote2` | The helper's side of repository format 2: what `list` and `fetch` read from the log | client, filelock, git_util, refs, repolog |
| `repair2` | `repair` for a repository in format 2: it only adds, and nothing it takes out of use is ever deleted | client, fence2, git_util, leftovers, listing, lists2, numbering, packs, payload2, push2, remote2, repolog, report, scratch, upgrade2 |
| `repolog` | The log of repository format 2: one write-once file per change | __init__, client, git_util, later, listing, numbering, packs, refs, report |
| `report` | One report object per command: what was said, and how the command ended | git_util, still, url |
| `safety` | Pre-flight safety checks preventing repository corruption and sync loops | client_base, git_util, seafile_paths, sqlite_read, url |
| `scratch` | what a command that reads every pack of a repository needs: a scratch repository, packs downloaded and checked into it, room for it | client, git_util, packs, units |
| `seafile_paths` | Unified discovery of Seafile client data and database paths | - |
| `servertest` | A test the tool makes of the server before it relies on it | client, numbering |
| `settings_report` | what `git-remote-seafile doctor` says about settings: each one, its value, its source | config, git_util, url |
| `sqlite_read` | open a Seafile client database without disturbing it | git_util |
| `still` | Tells a person at a terminal that a command which has printed nothing for a while still works, and what it waits for | - |
| `units` | How the tool writes a byte count | - |
| `upgrade2` | `upgrade`: move a repository made by an earlier version to format 2, in place, and take in what an old client wrote afterwards | backup, client, diagnose, doctor2, fence2, freshcopy, git_util, library_setup, listing, lists2, packs, payload2, quota, refs, repolog, report, scratch, servertest, still |
| `upgrade_all` | `upgrade seafile://<library> --all`: every repository of a library, found, shown and converted one at a time | backup, client, doctor2, repolog, upgrade2, url |
| `url` | Seafile URL parsing and normalization for git-remote-seafile | - |
| `utf8_mode` | Every command that hands names to git or to the disk runs in Python's UTF-8 mode (POSIX): :func:`restart_if_needed`, the first thing each entry point does | - |
| `winpaths` | Windows extended-length (`\\?\`) and typed path helpers so paths past 260 characters and distinct path shapes stay separate | - |

### The snapshot tool (`git_remote_seafile/snapshot/`)

| Module | What it does | Uses |
| :--- | :--- | :--- |
| `snapshot.__init__` | Snapshot a working tree -- including gitignored files -- into a Seafile remote | climb, branches, cli, cli_args, cli_checks, common, embedded, first_run, fsutil, gitrun, guards, hashing, lock, mtimes, payload_cli, payload_gc_run, payload_guards, payload_history, payload_manifest, payload_repair, payload_restore, payload_upload, placement, prewrite, profile, remote_ops, restore_names, restore_only, restore_run, run_settings, runreport, stage, status, subcommands, vault_store, virtualenv |
| `snapshot.branches` | The branches of the vault: the current tip, moving and setting aside a branch, and which commit the next snapshot extends after a fetch | git_util, refs, common, gitrun, payload_cli, payload_upload, run_settings, runreport |
| `snapshot.cli` | The entry point of `git seafile-snapshot`: runs the command that was typed, and one snapshot from the checks to the push | __init__, payload2, report, branches, cli_args, cli_checks, common, embedded, first_run, gitrun, guards, lock, mtimes, payload_cli, payload_gc_run, payload_upload, placement, prewrite, profile, remote_ops, restore_run, run_settings, runreport, stage, status, vault_store, units, url, utf8_mode |
| `snapshot.cli_args` | The command line of the snapshot tool: every option, defined once, and the parser of each command | common, payload_cli, subcommands, url |
| `snapshot.cli_checks` | What is wrong with a command line that parses, and the settings a run uses once the remembered ones are filled in | git_util, cli_args, common, first_run, guards, payload_gc_run, prewrite, remote_ops, restore_only, restore_run, run_settings, stage, subcommands, vault_store, url, winpaths |
| `snapshot.common` | The constants and the error that every module of the snapshot tool shares | __init__, client_base, fence2, repolog, upgrade2 |
| `snapshot.embedded` | Repositories inside the source, whose files are captured as plain files, and names that differ only in case | git_util, common, fsutil, gitrun, payload_manifest, prewrite, stage, winpaths |
| `snapshot.first_run` | Which folders a default exclude may leave out, the question a first run asks about them, and the warning about files that look like credentials | git_util, common, embedded, fsutil, gitrun, prewrite, run_settings, stage, virtualenv, units, winpaths |
| `snapshot.fsutil` | Long-path filesystem walk, relative path, and junction helpers for the snapshot tool | git_util, winpaths |
| `snapshot.gitrun` | How the snapshot tool runs git: the environment, the limits, the progress line, and what an answer or a failure means | __init__, children, git_util, common, lock, units |
| `snapshot.guards` | Where a vault goes when none is named, and the refusal of a source or a vault inside a library that a Seafile client syncs | common |
| `snapshot.hashing` | Hashes many large files at a time, as many as the disk can feed | climb, units |
| `snapshot.lock` | The lock of a vault, and whether the process that holds it still runs on this machine | children, filelock, common |
| `snapshot.mtimes` | Modification times: recorded in a snapshot, and set again on what a restore wrote | report, gitrun, payload_cli, payload_manifest, payload_upload, restore_names, vault_store, winpaths |
| `snapshot.payload_cli` | The large-file options, what a vault remembers of them, and the large-file step of a snapshot run | doctor2, payload2, repolog, branches, common, gitrun, payload_gc_run, payload_guards, payload_history, payload_manifest, payload_restore, payload_upload, run_settings, vault_store, units, upgrade2, url, winpaths |
| `snapshot.payload_gc_run` | `payload verify` and `payload gc`: which large files the history of the repository needs, and taking the others out of use | client, fence2, git_util, listing, lists2, payload2, refs, repolog, report, common, gitrun, payload_guards, payload_history, payload_manifest, payload_restore, payload_upload, placement, profile, remote_ops, runreport, vault_store, units, upgrade2 |
| `snapshot.payload_guards` | What is asked before and after large files move: quota, space, a newer tool, an incomplete history, files that changed meanwhile | client, git_util, later, listing, payload2, quota, common, gitrun, units, winpaths |
| `snapshot.payload_history` | What older snapshots name that the kept ones do not, for `payload gc --payload-keep` | git_util, report, common, gitrun, payload_manifest, payload_upload |
| `snapshot.payload_manifest` | The manifest, a snapshot's list of its large files: made, checked and read; and the cache of their hashes | client, climb, git_util, payload2, common, fsutil, gitrun, hashing, payload_guards, payload_upload, prewrite, units, winpaths |
| `snapshot.payload_repair` | Repair of a damaged payload object, without deleting or renaming anything (ported from 0.10.18) | climb, object_repair, common |
| `snapshot.payload_restore` | Fetches the large files of a snapshot, checks each against its hash and puts it in place; also continues a restore that stopped | client, client_base, fileplace, git_util, listing, payload2, common, fsutil, gitrun, payload_guards, payload_manifest, payload_upload, restore_names, restore_only, runreport, still, units, url, winpaths |
| `snapshot.payload_upload` | Finds, hashes and uploads the large files of a snapshot, and checks before and after the push that the server has them | client, climb, git_util, lists2, object_repair, payload2, repolog, report, scratch, common, gitrun, payload_guards, payload_manifest, payload_repair, payload_restore, prewrite, profile, units, url, winpaths |
| `snapshot.placement` | Which files go to the large-file store and which to git: what the automatic rule did, and the measurements it rests on | payload2, payload_upload, run_settings, vault_store, units, winpaths |
| `snapshot.prewrite` | Writes git's loose objects several at a time before `git add`, and works out what there is to stage | climb, excludes, common, embedded, fsutil, gitrun, stage, units, winpaths |
| `snapshot.profile` | How the vault stores its objects (compressed or raw), the space a run needs, and packing the vault | git_util, common, fsutil, gitrun, lock, payload_manifest, prewrite, run_settings, stage, units, url, winpaths |
| `snapshot.remote_ops` | The remote of a vault: whether it is the right one, pushing a snapshot to it, and what was last pushed | branches, common, gitrun, payload_guards, payload_upload, runreport, url |
| `snapshot.restore_names` | Names and links the target volume cannot hold as the snapshot has them | common, fsutil, gitrun, payload_manifest, winpaths |
| `snapshot.restore_only` | `restore --only PATH`: which part of a snapshot a restore writes | common, gitrun, payload_manifest, payload_upload |
| `snapshot.restore_run` | `restore` and `restore-drill`: clone, check out, verify, and undo or continue a run that failed | git_util, repolog, report, common, fsutil, gitrun, guards, mtimes, payload_guards, payload_restore, payload_upload, remote_ops, restore_names, restore_only, runreport, stage, vault_store, units, upgrade2, winpaths |
| `snapshot.run_settings` | The settings a vault remembers between runs, and the remote and source found from them | git_util, common, gitrun, guards, payload_guards, remote_ops, vault_store, url |
| `snapshot.runreport` | The report of a run: its counted warnings, its exit code and its `--json` document | report, common, url |
| `snapshot.stage` | Stages the source into the index of the vault, applies the excludes and writes the snapshot commit | excludes, git_util, branches, common, embedded, first_run, gitrun, mtimes, payload_guards, payload_manifest, prewrite, winpaths |
| `snapshot.status` | `status`: what a snapshot would capture now, and what was pushed; it changes nothing | branches, embedded, gitrun, lock, mtimes, payload_cli, payload_manifest, payload_upload, remote_ops, runreport, stage, units, winpaths |
| `snapshot.subcommands` | The commands of the snapshot tool, and which options each one reads | - |
| `snapshot.vault_store` | Makes the vault repository and keeps its git settings right: the committer, exact bytes, and how the source folds case | git_util, common, fsutil, gitrun, prewrite, run_settings, stage, winpaths |
| `snapshot.virtualenv` | whether a folder with a `pyvenv.cfg` holds only what a virtualenv, its tools and the packages in it put there | git_util |

### The file store, `sfblob` (`git_remote_seafile/blob/`)

| Module | What it does | Uses |
| :--- | :--- | :--- |
| `blob.__init__` | The blob store: large, immutable, rarely read data kept on a Seafile library under its SHA-256 | - |
| `blob.batch_put` | Batched upload of small objects | store, transfer, client |
| `blob.cache` | The local cache of fetched objects | appdirs, refs, filelock, git_util |
| `blob.cli_change` | `delete` and `undo` | cli_common, cli_put, cli_read, overlay, overlay_hk, overlay_ops, overlay_session |
| `blob.cli_common` | What every overlay command shares: the printer, the machine, and small helpers | format_v1, metacache, names, overlay, overlay_ops, overlay_session, settings, store, client, git_util, quota, units, url |
| `blob.cli_put` | `put`: the plan, the "already there" check and the write | cli_common, freshness, hashcache, names, opening, overlay, overlay_ops, overlay_put, overlay_session, progress, store, client, excludes, git_util |
| `blob.cli_read` | `get` and `ls` | cli_common, names, overlay, overlay_ops, overlay_session, placement, recover, refs, store, client, git_util, still, winpaths |
| `blob.cli_setup` | `init`, `migrate`, `root`, `config` and `free` | backup, cli_common, freshness, gcreport, names, overlay, overlay_hk, overlay_migrate, overlay_ops, overlay_put, overlay_session, pins, record, refs, settings, store, client, library_setup, upgrade2, url |
| `blob.cli_status` | `status`, with `--verify` and `--repair` | batch_put, cache, cli_common, format_v1, metacache, overlay, overlay_hk, overlay_ops, overlay_put, overlay_session, pins, recover, refs, runs, settings, store, client, listing, quota |
| `blob.format_v1` | The overlay store's format v1: every file kind, serialised and parsed | later |
| `blob.freshness` | The freshness proof `gc` needs before it decides anything from a listing | store_base, client, listing |
| `blob.gcreport` | `gc` in this version: a report, and nothing else | pins, store |
| `blob.hashcache` | `put` does not read a file again when it cannot have changed | snapshot.payload_guards, snapshot.payload_manifest, snapshot.payload_upload, winpaths |
| `blob.metacache` | The local cache of an overlay store's records and folder listings, stage 1 | - |
| `blob.names` | Names: how a stored name is made from a path, and where a stored name may be restored | appdirs, git_util, url, winpaths |
| `blob.opening` | Opening a store, and whether the account's quota has room | cache, store, client, quota, units, url |
| `blob.overlay` | The overlay store's core, as pure functions over a listing | format_v1, settings |
| `blob.overlay_cli` | The commands of the overlay store | __init__, appdirs, cli_change, cli_common, cli_put, cli_read, cli_setup, cli_status, format_v1, names, overlay_hk, overlay_put, overlay_session, store, client, git_util, report, url, utf8_mode |
| `blob.overlay_gc` | A freeing run's second half: tombstone, re-read, rescue, and the run's own delete | batch_put, format_v1, freshness, overlay, overlay_migrate, proof, recover, runs, settings, store, client, listing |
| `blob.overlay_hk` | One freeing run of the overlay store: read, verdict, decide, then `overlay_gc.quarantine` | format_v1, freshness, overlay, overlay_gc, overlay_ops, overlay_put, proof, recover, runs, settings, store, client, units |
| `blob.overlay_migrate` | `sfblob upgrade`: a 0.11 store becomes readable by the overlay commands | gcreport, overlay, overlay_put, pins, putlog, record, recover, refs, store, client_base |
| `blob.overlay_ops` | `delete` and `undo` as operations on an overlay store | freshness, overlay, overlay_put, proof, settings, store, client |
| `blob.overlay_put` | The writer of the overlay store's `put`: pending file, objects, layer | batch_put, format_v1, freshness, metacache, names, overlay, proof, settings, store, transfer, client, climb, listing, numbering |
| `blob.overlay_session` | The one session opener of the overlay commands: every verb opens its store through here | metacache, opening, overlay_put, store, client, url |
| `blob.pins` | Pins: what keeps an object from garbage collection | refs, store_base, client |
| `blob.placement` | Where a `get` without `-o` puts a file another account wrote | cli_common, overlay, overlay_session, store, client |
| `blob.progress` | What a long `put` says while it runs: a command that prints nothing for an hour looks hung and gets killed, and a killed upload starts again | - |
| `blob.proof` | The one place that asks again when a listing could not be proved | freshness |
| `blob.putlog` | A local log of what this machine put, so a lost reference can be found again by its file name | cache |
| `blob.record` | The record file: `path -> reference` for a folder, one sorted line per entry | refs |
| `blob.recover` | Bring an object back from the copies that were set aside, or from the library's trash | names, store_base, client, listing |
| `blob.refs` | References: `sha256:<64 lowercase hex>`, and short forms of at least six hex characters | - |
| `blob.runs` | The run files of `gc`: a start, an end, and the clock between them | store_base, client |
| `blob.settings` | The store's settings in one place: the constants every module used to define for itself, and the one function that says why a `config NAME VALUE` must refuse | - |
| `blob.store` | One store on one Seafile library: `put`, `get`, `cat`, `exists`, `stat` | cache, freshness, pins, recover, refs, store_base, transfer, client, client_base, fileplace, git_util, listing, object_repair |
| `blob.store_base` | Shared exception types and failure helper for the `sfblob` object store | client_base |
| `blob.transfer` | Many small files of one folder in one transfer: the zip read | git_util |

<!-- end of the module index -->
