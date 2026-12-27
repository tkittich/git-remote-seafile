# Architecture & Design Specification: git-remote-seafile

**Status**: implementation reference for the current release (the version in `git_remote_seafile/__init__.py`) — describes what the code does *today*.  
Per-release history lives in [CHANGELOG.md](CHANGELOG.md), not here.

**Repository**: [tkittich/git-remote-seafile](https://github.com/tkittich/git-remote-seafile)  
**Upstream interest**: [haiwen](https://github.com/haiwen) (Seafile ecosystem) — see §8

**Companion documents**: [USER_GUIDE.md](USER_GUIDE.md) (operator-facing), [SECURITY.md](SECURITY.md)  
(credentials, threat model, reporting), [RUNBOOK.md](RUNBOOK.md) (recovery procedures),  
[SNAPSHOT.md](SNAPSHOT.md) (the whole-tree capture tool).

---

## 1. Executive Summary

`git-remote-seafile` introduces native Git remote support for Seafile servers using Git's standard Remote Helper specification (`gitremote-helpers(7)`).

It allows Seafile users and organizations to use existing Seafile libraries for private, TLS-secured, access-controlled Git repository hosting without:

1. Deploying a separate Git server (e.g. GitLab, Gitea), or
2. Experiencing the performance thrashing and data corruption that occurs when placing live `.git/` working trees inside desktop-synced folders.

The helper is a **transport**: it moves commits. A commit contains only what the repository's `.gitignore` permits, so a companion tool captures the rest — see §4.10.

---

## 2. Background & Problem Statement

Seafile's desktop synchronization client (`seaf-daemon`) is designed for document and file synchronization. When developers store active code repositories within synced libraries (e.g. `Documents/code/`), pathological failure modes emerge:

1. **Continuous Thrashing**: Git operations frequently write to `.git/` (`index.lock`, `objects/tmp_obj_*`, `COMMIT_EDITMSG`, `refs/heads/*`). Each write triggers full-library re-index cycles (hundreds of cycles daily).
2. **Lock Synchronization**: Ephemeral `.git/*.lock` files are synced across devices, locking Git on secondary machines.
3. **Conflict Storms**: When two machines edit code concurrently, the sync daemon generates `* (SFConflict ...).*` duplicate files rather than performing a 3-way line merge.

Attempting to fix this by modifying the desktop client to understand Git is technically fragile due to platform differences, stat cache discrepancies in `.git/index`, and concurrent worktree races.

### 2.1 Why Client-Side Daemon Patches Fail (Case Study: `vacaboja/seafile`)

Recent community efforts (such as the `vacaboja/seafile` fork and [PR #2988](https://github.com/haiwen/seafile/pull/2988) to `haiwen/seafile`) attempted to solve Git object loss by modifying the Linux sync daemon (`daemon/wt-monitor-linux.c`):

- **The specific bug addressed**: Upstream Seafile intentionally ignores `IN_CREATE` for regular files, assuming GUI copy tools will later fire `IN_CLOSE_WRITE`. When Git creates objects or packfiles via the `link(2)` syscall (hard links) or atomic link-renames, `IN_CREATE` fires on the directory, but **no file descriptor is opened or closed**. Upstream Seafile drops `IN_CREATE`, misses the file entirely, and silently omits the Git object from server uploads ([haiwen/seafile#2677](https://github.com/haiwen/seafile/issues/2677), [#2833](https://github.com/haiwen/seafile/issues/2833)).
- **The fork's workaround**: Queues `IN_CREATE` events in a 1-second timeout hash table (`recheck_accu`) and checks if nanosecond `st_mtim` remains unchanged, synthesising a deferred `WT_EVENT_CREATE_OR_UPDATE`.
- **Why client-side patches remain fundamentally insufficient**:
  1. **Platform-isolated**: The patch is strictly Linux-only (`wt-monitor-linux.c`), ignoring Windows and macOS.
  2. **Multi-file race conditions**: Commits write loose objects, `.git/index`, and `refs/heads/*` non-atomically. Asynchronous HTTP block syncing means peers can receive an updated branch ref before the underlying object blocks finish uploading, crashing commands with `fatal: bad object HEAD`.
  3. **Lock file propagation**: `.git/*.lock` files still sync across devices, freezing active repositories on secondary machines.
  4. **Merge conflicts**: Offline or simultaneous commits continue generating unresolvable `(SFConflict ...)` files rather than 3-way Git merges.

### 2.2 Sync-Client Pitfalls: Same-Second Edits & Windows File Locks

Desktop and CLI syncing of active code introduces additional client-level failure modes:

1. **1-Second `mtime` Truncation ("Racy Sync")** *(all platforms)*:  
   Seafile's index format (`common/index/index.c`, adapted from Git's internal directory cache) zeroes sub-second timestamps (`ce_mtime.nsec = 0`) and stores modification timestamps in integer seconds (`ce_mtime.sec`), with Git's `is_racy_timestamp` check compiled out under `#if 0`. If an automated script, compiler, or Git command modifies a file multiple times within the **same second** without altering the byte length (reproduced on Windows Client 9.0.22 and Linux `seaf-cli` 9.0.22):
   ```text
   Disk mtime == Index mtime  AND  Disk size == Index size
   ```
   Seafile concludes the file is unchanged, silently skipping the update until a later touch or full library rescan.
2. **Mandatory File Locking (`ERROR_SHARING_VIOLATION` / Error 32)**:  
   Unlike Linux advisory locks, Windows enforces mandatory sharing locks. When Seafile detects `FILE_NOTIFY_CHANGE_LAST_WRITE` via `ReadDirectoryChangesW` (`wt-monitor-win32.c`), it immediately opens the file for block hashing. Rapid atomic saves (`write temp` -> `rename`) or Git index updates collide with Seafile's open read handle, resulting in `Permission denied` errors in editors and compilers.
3. **`ReadDirectoryChangesW` Event Overflows**:  
   Rapid bursts of filesystem operations (e.g. `git checkout` or `git rebase` touching dozens of files in milliseconds) easily overflow the client's 1 MB event buffer (`ERROR_NOTIFY_ENUM_DIR`), forcing costly full-library directory rescans after temporary Git lock files have already vanished.

### 2.3 The Approach: an API-Driven Git Remote Helper

Instead of synchronizing the local `.git/` directory, the developer's working tree remains completely outside Seafile's file watcher. Git uses Seafile Server as an authentic remote destination over the standard **Seafile Web API (`/api2`)**.

---

## 3. Invariants

These hold on every code path, and each is the reason some check below exists. They are stated as obligations on the implementation, not as descriptions of any one release.

### 3.1 Transport

- **Objects travel as packs, never loose.** Every `git push` transfers exactly two files per pack — `.pack` and `.idx` — regardless of commit size. A standard commit's dozens of loose objects would otherwise become dozens of HTTP requests.
- **Refs are written last.** A ref must never name an object the remote does not already hold. Objects upload first; the ref write is the commit point.
- **The helper does not touch tracked content.** Push and fetch never modify the working tree, the index, or local refs. Packs are staged on disk under `.git` and streamed to Seafile with `StreamingMultipartFile`, without buffering gigabyte payloads in memory; the staging directories are removed in a `finally`.
- **One sanitizer, one direction.** Every `error <dst>` protocol line goes to `stdout` through the same sanitizer; human-readable diagnostics go to `stderr`. Mixing them corrupts the wire protocol.

### 3.2 Storage

- **The remote layout is a log and its files, and nothing else is assumed to exist.** `log/` (one write-once entry per change), `objects/pack2/` (packs), `lists2/` (what was retired). A repository is readable by any client that follows the layout, without a local database.
- **Every remote-supplied name is validated before use.** Packfile names must match a strict regex; ref names must satisfy the rules of `git check-ref-format` as measured, not as assumed.
- **The newest log entry is the only source of truth.** The helper keeps no cache of remote state between invocations. This costs efficiency (§7) and buys the property that two machines cannot disagree about the remote because of stale local state. One record is kept, and it is a safety net, never a source: `<git-dir>/seafile-advertised/<remote>` holds what the remote last advertised, only where git set `GIT_DIR`, so that a `--prune` fetch against an advertisement that is suddenly empty is refused instead of deleting every tracking ref (ROADMAP Z27). Nothing is ever read from it to decide what the remote holds; a remote emptied on purpose is synchronised by deleting the file the message names.

### 3.3 Concurrency

- **A change counts only when it reads back as the writer's own bytes.** Seafile exposes no atomic server-side primitive — `replace=1` is last-writer-wins and `replace=0` renames rather than failing — so no scheme built from files and clocks can provide mutual exclusion. A write-once name does provide *detection*: the writer writes the next number and reads the plain name back, and has won only if the bytes are its own. Nothing is held, so nothing can be left held (§4.4).
- **A lost race is loud, a lost answer is retried.** The loser changes nothing and says so; a write whose read-back failed says "may or may not have been made", and the same command run again finds its own entry or makes the change.
- **Every delete follows an entry that no longer names the file**, and that entry is read back as ours first (§4.5). A delete that is late or sent twice costs nothing.
- **No external command runs unbounded.** Every `git` invocation is bounded by a wall-clock ceiling, and a timeout is a failure rather than a silent truncation.


### 3.4 Data safety

- **Nothing is deleted until its replacement is proven present.** The consolidated packfiles must be listed back at their expected sizes before any superseded pack is removed (§4.5).
- **A refusal beats a guess.** Configuration that is contradictory, a remote that cannot be read, a probe that cannot answer — each is an error, not a default. The recurring failure this prevents is the silent one. The exception is a numeric tuning key (§4.8): an implausible value falls back to the documented default with a warning, because a typo in a timeout must not stop a push that would have worked.
- **Ambiguity is reported, never resolved silently.** The snapshot tool's excludes are opt-in for exactly this reason: `node_modules` is reproducible, `.env` is not, and the tool cannot tell them apart.
- **The source tree of a capture is read-only.** The snapshot tool's vault is a *second* repository whose work-tree is the source; the source's index and refs are never written (§4.10).

### 3.5 Adaptation

The tools run on a laptop's NVMe drive, a spinning disk, a VPN and a Seafile behind a proxy with a body limit nobody wrote down. A constant tuned on one of them is wrong on the next, so:

- **Measure the machine; do not assume it.** What depends on the disk, the link or the server (how many writers, how big a pack, whether to deflate, which files travel as payload) is chosen from a measurement taken during the run. A constant survives only as a ceiling, a first guess, or the answer when nothing can be measured. Where this already holds: the compression sample (`snapshot/profile.py`), the link probe behind `--payload-min-size=auto`, the pack cap halved when an upload is refused, the sliding stall limit, the writer ramp in staging (`snapshot/prewrite.py`), the payload hashing ramp (`snapshot/hashing.py`) and the upload ramp (`snapshot/climb.py`: the one search both use, with patience for a shelf in the curve and a halving when the server pushes back).
- **Adaptation changes speed, never what is stored.** The recorded tree, the objects and the refs are identical whatever was chosen, and a measurement that fails or is inconclusive falls back to the plain path. An optimisation that cannot be switched off by its own failure does not belong here.
- **Start cautious and grow only on evidence.** A step up is kept when it pays (a margin, not a hair) and undone when it does not, and it must never make the worst machine slower than the code without it.
- **A typed setting beats a measurement; a default never beats a typed setting.** An explicit flag or environment variable fixes the value and turns the measuring off.
- **Say what was chosen.** One line, so a slow run can be read afterwards ("settled on 4 ... files/s by process count").
- **Every adaptive rule is tested on made-up machines.** A controller takes its readings as arguments, so a test can feed it a fast disk, a saturating one and a spinning one, and must go red when the rule is removed.

---

## 4. Protocol

### 4.1 Wire Protocol (Git Core ↔ Helper)

```mermaid
sequenceDiagram
    autonumber
    participant Git as Git Client
    participant Helper as git-remote-seafile
    participant API as Seafile Server API

    Note over Git,Helper: Capability Handshake
    Git->>Helper: capabilities
    Helper->>Git: fetch<br/>push<br/>option<br/>object-format

    Note over Git,Helper: Option Negotiation
    Git->>Helper: option object-format true
    Helper->>Git: ok

    Note over Git,Helper: Ref Discovery
    Git->>Helper: list
    Helper->>API: GET log/ (newest entry: refs, head, packs)
    API-->>Helper: the entry's bytes
    Helper->>Git: :object-format [sha1|sha256]<br/>[sha] refs/heads/main<br/>@refs/heads/main HEAD

    Note over Git,Helper: Push Transaction
    Git->>Helper: push refs/heads/main:refs/heads/main
    Helper->>API: GET log/ (newest entry; checked against what this clone has seen)
    Helper->>Helper: git pack-objects (stage to disk under .git)
    Helper->>API: GET upload-link for objects/pack2/
    API-->>Helper: temporary upload URL
    Helper->>API: POST pack-[sha]-[start]-[rand].idx, then .pack
    Helper->>API: GET objects/pack2/ (every file listed at its local size)
    Helper->>API: POST log/[n]/[next number] (the new state)
    Helper->>API: GET that name back (our bytes: the push counts)
    Helper->>Git: ok refs/heads/main
```


**Capability matrix.** What the helper advertises and what it deliberately does not:

| Feature | Status | Notes |
| --- | --- | --- |
| `fetch`, `push` | Advertised | Pack-based; refs are plain files (§4.2) |
| `option object-format` | Advertised | The format is reported from the refs themselves; an explicit algorithm is accepted and the remote's real format wins |
| `option dry-run` | Accepted | `git push --dry-run` reports without a write |
| `option cas <ref>:<sha>` | Accepted | `git push --force-with-lease`. A push over a lease may rewrite history, but only over the value the user saw (an empty value means "must not exist"); otherwise `stale info`. Updates, deletions and `--dry-run`. A value not of that shape is `unsupported` |
| `option progress`, `option verbosity` | Accepted | No effect |
| any other `option` | `unsupported` | Git then proceeds without it |
| Atomic push (`--atomic`) | Accepted in effect | One push is one log entry, so all refs move together or none do |
| Push options (`-o`), `followtags`, signed pushes | Not supported | Not advertised, so git refuses them up front |
| Peeled tag lines (`^{}`) | Not advertised | Git peels locally after fetching the objects |
| `stateless-connect`, `import`/`export` | Not supported | Packs are transferred whole, not negotiated |

A push is one write-once log entry, so it does not depend on a request being atomic. The helper reads the newest entry, decides each ref (namespace, local ref, remote ref, fast-forward with `git merge-base --is-ancestor`, a `--force-with-lease` expectation, and a branch/folder clash), builds the pack excluding only objects the current tips cover, uploads it, lists the pack folder to check every file at its size, and writes the entry. If another client wrote that number first the push changes nothing and says so.

Fetch and enumeration details:

- **Ref enumeration is concurrent** (`ThreadPoolExecutor(max_workers=8)`) with a deterministic alphabetical sort on output, so wire-protocol ordering is stable while latency on many-ref repositories drops.
- **Smart pack fetch filtering** (`filter_existing_objects`): if every requested commit already exists locally, the pack download is skipped entirely. This is only sound when object presence implies object *completeness*, which holds for a full clone and not for a shallow or partial one. `objects_may_be_incomplete()` withholds the skip when `git rev-parse --is-shallow-repository` is true, a promisor remote is configured, or the repository borrows objects (`objects/info/alternates`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`: the tips can resolve through another store, and a skip would leave this clone depending on it), and the probe fails safe: if it cannot answer, the pack is fetched. Note that the helper never *creates* such a repository — it implements neither Git's `depth` nor `filter` option — so the guard exists for a repository that is shallow or partial for some other reason (§7).
- **`fetch_pack_artifact` owns the stream → capped-fallback → size-verify pattern** shared by fetch and gc, so gc's index downloads gain the size check fetch already had. The in-memory fallback is capped at the size the listing gave, or at 16 MB when it gave none (a hostile body behind a small listing is refused, not buffered), and errors are surfaced to `stderr`.
- **A listed pack that 404s at download is re-listed once and retried** (`ListedPackVanishedError`). A concurrent gc merges and removes the pack between the listing and the GET; the fresh listing drops the dead name and names the merged replacement, whose objects cover what was lost. A second failure — and requested tips still missing after the retry — fails the fetch loudly: a scheduled fetch that cannot serve its refs must say so rather than return half a repository, and the failure names `test <url>` because the remaining causes (a proxy answering 404, a lost pack) need a human.
- **Pack installation** (`install_packfile`) **makes both publish targets writable before `os.replace`.** Git writes pack and index files `0444`; replacing a read-only *destination* fails on Windows, where POSIX needs only directory write permission. Where the destination is on the same volume, a staged pack is renamed rather than copied.
- **Multipart header parameters are sanitized**, and stream seek offsets are preserved, before any upload.
- **`--dry-run` is accepted rather than refused.** Git sends `option dry-run true` ahead of the push commands and *aborts* on `unsupported` (`fatal: helper seafile does not support dry-run`, exit 128), so accepting it is what makes the flag usable at all. The dry-run path reproduces the real path's decisions and emits the same `ok`/`error` lines while building no packfile and writing nothing.
- **Object format is negotiated on the wire.** The helper advertises `option` and `object-format`, replies `ok` to `option object-format` in its documented forms (`true`, or an algorithm pin it advertises against rather than enforces), and emits `:object-format <alg>` during `list` by inspecting remote ref hash lengths — enabling native push and clone of SHA-256 repositories. For an empty remote the format is not inferable this way (§7).
- **UTF-8 and LF discipline is normalized at the CLI entry point** for every subcommand, so a Windows console's default encoding cannot corrupt a ref name mid-protocol.
- **Non-UTF-8 repository filenames are handled with `surrogateescape`** rather than crashing the listing.

### 4.2 Remote Repository Layout

Within the designated Seafile library (created via the Seafile Web UI, such as an unsynced dedicated library like `code`, or an ignored subfolder of a synced library), each Git repository is stored as a write-once log and the files it names:

```text
/<repo-path>/
├── log/<n // 1000>/<n, 10 digits>   <- one write-once entry per change: the whole state
├── objects/pack2/
│   ├── pack-<stem>-<start>-<rand>.pack   <- packs (upgraded ones keep their old names)
│   └── pack-<stem>-<start>-<rand>.idx
├── lists2/                          <- retired-file lists, each named by an entry and checked by hash
├── refs/heads/UPGRADED do not delete (SFConflict upgrade ...)   <- the fence: an empty marker
├── objects/pack/pack-da39a3...{pack,idx}                       <- the fence: a valid empty pack
└── .git-lock.d/000...0.json                                     <- the fence: a ticket that never expires
```

An entry is one line of canonical JSON (format, number, parent id, nonce, refs, head, object format, packs with size and SHA-256, indexes, retired lists, floor, lost, broken, seen, taken-in) and a second line holding the SHA-256 of the first. The three fence files exist only to make versions 0.10 and earlier fail on an upgraded repository without changing anything. Only `refs/heads` and `refs/tags` are treated as ref namespaces; other refs are not advertised, not pushed, and not carried by a mirror push.

The default branch (`HEAD`) is a field of the entry. `set-head` writes an entry and reports the value it replaced, so changing a remote's default branch is observable rather than silent.

Ref names are validated against measured `git check-ref-format` behaviour rather than a guess: `@` is permitted *inside* a component (`refs/heads/@` is legal), while a bare whole-name `@` (the HEAD alias) and any `@{` sequence are refused. A branch and a ref folder of the same name (`a` and `a/b`) cannot both exist; a push that would make one is refused.


### 4.3 Seafile Web API (`/api2`) Surface

`git-remote-seafile` uses exclusively standard, stable endpoints:

1. **Authentication**: Reuses existing desktop client tokens (`Accounts` table in `accounts.db`) or token headers (`Authorization: Token <token>`). Precedence is documented in [USER_GUIDE.md](USER_GUIDE.md) §6 and [SECURITY.md](SECURITY.md). The token never follows a redirect out of the server's URL (its path included: a server under `/seafile` that redirects to another path of the same host gets no token there), and an upload answered with a redirect is an error, never re-sent to the new address (review 06cc623).
2. **Directory Listing**: `GET /api2/repos/{repo-id}/dir/?p=/{repo-path}/log/` (and `log/<shard>/`), the large-file and list folders, and `refs/` only to notice what an older version wrote
3. **Log Reading**: the newest entry under `log/`, and the one before it when it has to be checked, are read through a download link (item 5)
4. **Upload** (packfiles, entries, list files, large files):
   - `GET /api2/repos/{repo-id}/upload-link/?p=/{repo-path}/...`
   - `POST {upload-link}` with `multipart/form-data`. A file of the log and every file it names is written under a name used once, with `replace=0`, and read back
5. **Download Link**: `GET /api2/repos/{repo-id}/file/?p=/{repo-path}/{file}` returns a short-lived URL, which is then fetched directly. A 404 means the file is not there. **Seafile Professional answers a file under a folder that does not exist with 403** (one level missing, the same body as a real permission refusal) **or a 500 page** (two or more), where CE answers 404 (issue 6, measured on 13.0.29 for the owner and a shared user under every folder permission). The first push to a new path looks for the log before any folder exists, so after a 403 or 500 the client asks for the listing of the file's own folder: only a clean 404 there reads as "not there yet". Anything else -- another status, a folder that lists, a listing that fails, a file at the library root -- keeps the error, because a ref wrongly read as absent is a ref a push may overwrite. A `DELETE /file/` under a missing folder answers the same way on Pro; the helper only deletes inside folders it has just listed.
6. **Deletion**: `DELETE /api2/repos/{repo-id}/file/?p=...` and `/api/v2.1/repos/batch-delete-item/`, only for names on a retired list that is old enough (§4.5); a folder delete only by the library's owner
7. **Directory creation**: `POST /api2/repos/{repo-id}/dir/?p=...` with `operation=mkdir`, one level at a time after a `GET` that answers 404. Seafile's mkdir is **create-or-duplicate**: a name that exists, or that another client creates in the same moment, answers success and makes a numbered copy beside it, numbered before the last extension (`.git-lock.d` -> `.git-lock (1).d`, `pack` -> `pack (1)`; measured on CE 13.0.28 and Pro 13.0.29). Nothing addresses the copy -- every later request names the directory by path, and two clients racing a first push both queued in the one lock directory -- so the parent is listed before and after each creation, and an empty copy that the creation made appear is removed -- but only of a folder the helper or the snapshot tool lays out itself (`_LAYOUT_DIR_NAMES` in `client.py`: `.git-lock.d`, `refs`, `heads`, `tags`, `objects`, `pack`, `lfs`, `payload`, and the two-hex fan-out under `lfs/` and `objects/`). A folder a person names -- the repository's own path, a branch namespace such as `refs/heads/feature/` -- may sit among their own files, so a copy of it is named in a `Warning:` and left. A copy that was there before (a person's own `app (1)`) is never touched, one that holds anything is named, not touched, and one another client already removed is not a failure. One folder of that kind is deleted on purpose: a nested ref's push makes `refs/heads/<dir>/` before it writes the ref, and when the write fails the folder is left empty, which makes every later listing of the refs refuse (measured on CE and Pro 13.0.29, ROADMAP AA10). The push notes which of those folders were absent before its upload and, if the write fails, deletes the empty ones, deepest first, under the lock; a folder that was already there, or that lists anything, is never touched.

The HTTP adapter's connection pool is widened so concurrent requests do not serialise behind a small pool. Hostnames and default ports are normalized before configuration and token lookups, so `seafile.example.com`, `seafile.example.com:443` and an explicit scheme do not become three different remote identities. An explicit port on the bare-host form is honoured rather than stripped (`:80` selects `http`, `:443` selects `https`, any other port keeps its number over `https`); and a non-numeric port is rejected as an invalid Seafile URL wherever the first segment is read as a host — `parse_seafile_url` and `normalize_netloc()` both name the port in the message, the latter through a guarded read rather than urllib's bare `ValueError`. In the bare form that needs a library and a path after the host (three segments): with fewer, `seafile://my.server:abc/repo` is read as a library called `my.server:abc` and fails later as "library not found".

Which of the first two path segments names the host is decided conservatively, because the `seafile://` form has no marker between them. A port or userinfo is treated as an instruction and always honoured; a bare dot is only a hint, and counts when the segment has the shape of a real hostname — dot-separated labels ending in an *alphabetic* label. A dotted *library* name therefore still works: `notes.v2` and `proj.2026` end in a numeric label, which no hostname can have, so `seafile://notes.v2/team/repo` is a library with a nested path. A name that is genuinely either way — `my.lib`, `files.local` — is read as a server, and the explicit-scheme form `seafile://https://<server>/my.lib/<path>` is how to say otherwise. Path segments are percent-decoded **before** they are split, so `%2F` cannot smuggle a separator past the `.`/`..` refusal.

#### 4.3.1 Compatibility matrix

The endpoints above are the documented v2 API. **The unit and end-to-end suites validate the helper against a stub**, which encodes the authors' beliefs about the server; **the real-server suite** (`tests/test_realserver.py`) checks those beliefs, and the container workflow (`.github/workflows/realserver.yml`) runs it against throwaway **CE and Pro** containers on `13.0-latest` with a second account (folder permissions, group-shared and group-owned libraries, two accounts racing a first push). CONTRIBUTING lists every measured difference between the stub and a server. The first real server exercised (Seafile CE 13.0.28, a scratch library, 2026-10-13) covered: the full push / clone / fetch / delete / `gc` / tail-merge / SHA-256 round trip, nine concurrent pushers through the lock, six concurrent pushers racing for one branch (exactly one wins; the rest are rejected non-fast-forward), and the API semantics the stub encodes (`DELETE /file/` removes directories, `DELETE /dir/` on a file is 404, `mkdir` of an existing directory is 201, a missing-file `DELETE` is 200, `Date` has one-second resolution, listing `mtime` is server-assigned integer seconds). The result that matters most is the one the stub could not have predicted: **concurrent same-path uploads silently produce `(SFConflict …)` copies** — see §3.3 and RUNBOOK §5.

| Component                              | Claimed support                | Evidence                                                                                                     |
| -------------------------------------- | ------------------------------ | ------------------------------------------------------------------------------------------------------------ |
| Seafile CE (Docker or bare)            | Supported, **tested**          | Exercised by hand on 13.0.28 and 13.0.29; the container workflow's CE leg (13.0.29, pinned by digest) runs weekly and before a release |
| Seafile Pro                            | Supported, **tested**          | No Pro-only call is made, but Pro answers differently: a file read or delete under a missing folder is 403 or a 500 page (§4.3, item 5), and folder permissions refuse with a bare 403. The real-server suite passed by hand against Pro 13.0.29, and the container workflow's Pro leg (public image, trial licence, pinned by digest) runs weekly and before a release. Not measured on Pro: the owner value of a group-owned library, an admin's view of a library it does not own, and anything above 5,100 entries in one folder; the owner guard reads `owner` and a group library's `owner_email` from the answers it was given, and 4.5 (who may compact) depends on them |
| Seafile 7.x – 12.x                     | Expected to work               | Endpoints are long-stable; **not** exercised in CI                                                           |
| SHA-256 repositories                   | Supported                      | Object format negotiated on the wire (§4.1)                                                                  |
| Encrypted libraries                    | **Refused**                    | `get_repo_id` reads the listing's `encrypted` flag and fails with a clear message (no password path exists)  |
| Single-upload size ceiling             | **Measured: ≈ 2 GiB**          | One CE 13.0.28 deployment accepted 1.75 GiB and reset a 2 GiB upload mid-transfer (a push that a server or a proxy refuses for its size is split and sent again); the helper therefore caps every pack it writes (`seafile.gcmaxpackmib`, default 1 GiB) and uploads any file of 1 GiB or more in `Content-Range` chunks, which the same server assembled correctly up to the 5 GiB tried |
| Directory listings                     | **Measured: unpaged**          | `GET /api2/repos/<id>/dir/` returned all 1,200 files of a directory on CE 13.0.28 (2026-10-28; first 130, later 1,200) and all 5,100 on CE and on Pro 13.0.29 (2026-11-10, `LargeListingTests`, one request each), and `page=2` or `per_page` are silently ignored: the same complete array comes back, so there is no page to ask for. The helper sends no paging parameter and treats the array as the whole directory; `test_a_listing_of_more_than_a_thousand_entries_is_complete_and_unpaged` pins both facts on a real server (the container workflow runs it). A server that truncated a listing would make a fetch advertise fewer refs, and `gc` mirror fewer; that is not defended against beyond the empty-listing refusal, and no limit above 1,200 entries is known |
| Server-side file locking               | Not used                       | Pro-only, and the owner is the Seafile *user* rather than the machine — see §7                               |
| `seaf-gc` (server storage reclamation) | Administrator's responsibility | Removing a pack from the repository does not free blocks until the server GC runs after the retention window |

Self-hosted instances on private CAs are the common case and are supported through the standard TLS environment variables; see [SECURITY.md](SECURITY.md) and [USER_GUIDE.md](USER_GUIDE.md) §6.

### 4.4 The Log

**Reading.** The highest numbered slot and the newest readable entry can differ. A gap, a wrong parent id or an unknown format is an error. A later valid entry can link past an old void slot. A void slot at the end leaves publication unresolved even on the first write. No writer may skip it. Only a diagnostic listing outside a repository can show a valid prefix with a warning. Git identifies a clone after the listing, too late to distinguish it from a pruning fetch. Refuse both, and always refuse strict reads or a wholly unreadable log. Preserve the damaged bytes. Follow RUNBOOK §2.

**Writing.** `commit(change)` reads the newest entry, builds the next state, writes the next number, reads the plain name back and compares. Equal bytes: the change counts. Other bytes: someone else wrote that number first; the writer starts again from the new state or reports the loss. Seafile answers both writers "stored" and keeps the loser as `<name> (1)`, so the answer to the upload says nothing; only the read-back does (measured, PROTOCOL F38).

**The bytes.** An entry's JSON, and every list file's, is read only in the writers' one spelling (sorted keys, no spaces, ASCII, whole numbers, no key twice): an entry in another spelling is damaged even when its checksum holds, so that a second, strict reader reads the same repository. A retired list's age is the server's listed time of the entry named by its `since`, so a later version that prunes the log must first record a time in the retired record.

**Rollback memory.** Each clone keeps the newest entry number and id it has seen (`.git/seafile-log-seen.json`). An entry that is older, or that does not descend from the remembered one, is "put back to an earlier state" and every command refuses until `doctor <url> --accept-rollback`. A damaged memory file is an error, never "seen nothing".

Writers of the local record lock a separate stable file across the read, comparison and replacement. Normal updates can only move forward. Explicit acceptance checks that the saved value has not changed. It restarts a 30-day wait for every eligible retired list, including those awaiting deletion or replaced by a merge. Damaged lists remain protected. If the local record cannot be saved after the restart, the longer wait still applies and acceptance must be retried.

**State.** `refs` and `head`; `packs` (name, size, SHA-256) and `indexes`; `retired` (a list's name, its hash, its kind — `replaced`, `removed`, `damaged` — and when); `floor` (the log number below which unnamed uploads may be swept); `lost` and `broken` (what `repair` found); `seen` (the list file holding what the last large-file cleanup saw) and `taken_in` (what `upgrade` took in).

**Upgrade.** `upgrade <url>` reads every pack and checks every branch (including packs 0.10's `gc --prune` set aside, when something is missing), copies the folder inside the library as `<name>.pre-0.12` (`--no-backup` skips it), takes the old repository's refs and packs into entry 0 (the commit point), moves the old ref folder aside as `refs.pre2-<id>`, writes the fence, and puts the old files on a `removed` list (30 days). Room for every copy is checked before anything is locked. A stopped run is finished by running it again. It runs forward only; the way back is the copy. A git folder that a sync put in the library is refused. `--all` finds every repository under a library or folder (`upgrade_all.py`) and converts them one at a time. A repository in the old format is never written by this version: a push is refused with the upgrade hint.

**Rules for a later writer.** What 0.12 does with a file of a later version cannot be changed any more, so a later version keeps to these (`tests/test_later_versions.py` tries each one):

1. A new encoding, a higher limit or a new list format comes after a **plain** log entry that raises `read`, and `write` with it. `write` alone is enough only for what no reader opens (a retired list), never for the encoding of the log itself. Use zstd, xz or bzip2: 0.12 knows them as later at the newest entry, at once. Any other bytes are damage to it, which it passes over one entry at a time, about four requests for each and in every command (1,500 entries: 12,010 requests; in zstd: 8). With another encoding, write a plain `read` 2 entry again regularly and never prune the last one: without one below, the advice is to restore a backup.
2. A new key in a list file, a manifest or a record is ignored by 0.12. So it never changes what the other keys mean unless the version number beside it is raised too (`format`, `min_git_remote_seafile`, `v`).
3. In an sfblob store the marker's `incompat` (or `ro_compat`, for writing only) is set **before** the first record with a new encoding or a higher limit. A new meaning takes `v` 2 or a name in `needs`, never `v` 1: `status --repair` deletes a `v` 1 record that is not valid.
4. Nothing new is put into `staging/` or `gc/runs/` of a store, or into `grs-tmp/` under a name that starts with a number: 0.12 cleans those. A new folder at the top of a store or a repository is left alone.

### 4.5 Cleaning Up

A push uploads one pack and deletes nothing. `gc` (`gc2.py`) does four things, each as *entry first, delete after* (§3.3):

- **Forget**: files on a retired list whose age has passed (replaced packs 1 day, removed files 30 days) are deleted — never a `damaged` list, and only names that match the allowlist (`objects/pack/…`, `objects/pack2/…`, `refs.pre2-…/`), whatever a list says. The entry that drops the list is written and read back first.
- **Sweep**: uploads below the `floor` that no entry names and that are older than 90 days.
- **Merge**: once `seafile.gcthreshold` small packs exist they are merged into packs of at most `seafile.gcmaxpackmib`; the merged packs are listed, size-checked and verified by hash before the entry that replaces the old ones is written. The replaced packs go on a `replaced` list.
- **`--full`**: packs again what the refs reach and what they do not, and puts the second pack on a `removed` list (a month), so a restored branch finds its objects. It needs the library's owner on Seafile Professional (a folder permission could hide refs).

A list that cannot be read and hash-checked means nothing is forgotten or swept in that run. Related details:

- **New packs publish `.idx` before `.pack`**, so a reader keyed on `.pack` names never sees a pack without its index.
- **Downloaded `.idx` files are validated with `git verify-pack`**, and packs are checked against the size and SHA-256 the entry records.
- **The scratch repository is initialised with the *remote's* object format**, and `verify-pack`/`index-pack` are run with it.
- **Scratch space comes from the system temporary directory** (`TMPDIR`, or `TEMP`/`TMP` on Windows) and is checked before the first download.
- **Removing a pack from the repository does not reclaim server storage.** Raw reclamation requires the administrator to run `seaf-gc` after the library's history window.

**Repair (`repair`, `repair2.py`)** only **adds**: a pack the log names that is missing, the wrong size or does not hash to its record moves to a `damaged` list (kept, never deleted); a ref that cannot be read to the end is recorded by name. The objects a lost pack held are taken from a retired pack the log still keeps, or else from the clone `repair` runs in, and uploaded under new names; a push does not do it, because the log still names the branch at the same commit and git sends nothing.


### 4.6 Git LFS

- Implements the official Git LFS line-based JSON custom transfer protocol, handling `init`, `upload`, and `download` events over standard I/O.
- Large binary assets are stored directly in Seafile `/lfs/` while commit histories stay small.
- Progress events carry incremental `bytesSinceLast` rather than total file size, so throughput rates and ETAs are accurate.
- Transfer scratch storage is placed under `.git/lfs/tmp` when available, eliminating cross-volume copies.
- **An upload is proven before git-lfs is told it is complete.** After the upload the object's directory is listed and the object must be there at its size; otherwise the event fails (`the server accepted the upload but lists ...`) and git-lfs retries or reports it. A 2xx alone is not proof: a proxy can acknowledge a failed upload, and git-lfs then records the object as pushed, so `git lfs prune` could remove the only copy. An object is uploaded as `<oid>.part-<token>` and renamed onto its oid, so two machines uploading one object leave no `(SFConflict ...)` copy; the folder is listed once after the rename: a `<oid> (1)` copy beside an object of the right size is removed, a wrong-size object under the oid is replaced by it, and a failed publish removes its part file (a push killed mid-way can leave one, harmless).
- A JSON line that is not an object is skipped with a warning, as a malformed line is; neither stops the agent.

A dual-remote configuration (GitHub plus Seafile) is a supported topology, but note the interaction: with `lfs.standalonetransferagent seafile` set, LFS objects route to Seafile **even when the Git remote being pushed is not Seafile**; so beside other remotes `lfs-setup` selects the agent through an LFS address (`remote.<name>.lfsurl`) given to the `seafile://` remotes only. See [USER_GUIDE.md](USER_GUIDE.md) §11.

### 4.7 Pre-flight Safety Guardrails (`safety.py`)

Before any push, the helper runs pre-flight checks to prevent data loss and filesystem thrashing:

1. **Zero-Configuration Client Discovery**: Reads the local Seafile desktop client's SQLite configuration (`repo.db`, discovered via `<ccnet>/seafile.ini`) to map all actively synced local libraries and their root directories (`discover_local_synced_libraries()`). A folder name is matched to the remote only when the library's repo id is otherwise unknown, so two local libraries that happen to share a folder name are not conflated.
2. **Trap 1 (Working Tree & Remote Collision)**: Detects if the current Git working tree resides inside a synced library and shares the exact path with the remote URL. Hard-aborts before locking or uploading, so server packfiles cannot download over an active working tree. During `git clone` no work tree can be named yet, so the guard resolves the *clone destination* from the `GIT_DIR`/`GIT_WORK_TREE` variables Git exports to the helper (measured: `GIT_DIR` is the destination's `.git`, absolute) before falling back to the process cwd — so cloning into a synced library is blocked regardless of where the clone was launched from.
3. **Trap 2 (Download Reflection Loop)**: Detects pushes into synced libraries where the remote subfolder is not listed in `seafile-ignore.txt`. Aborts to prevent the desktop client from downloading server packfiles back to the local drive. The helper's parser is deliberately more permissive than the client's: it is a safety net, not a reimplementation of the client's glob rules. The direction matters: a pattern the guard reads as covering the folder but the client would not honour (case-folded matches, a wildcard crossing `/`) lets the push proceed, and the client then downloads the packs back; the guard never blocks a push the client would have ignored.
4. **Library Typo Suggestions**: Uses fuzzy matching (`difflib.get_close_matches`) against `/api2/repos/` to suggest the intended library when a name is misspelled. Suggestions are built from the listing the lookup already fetched.
5. **Git Protocol Conformance**: Emits standard `error <dst> safety check failed: ...` lines on `stdout` and full human-readable diagnostic guidance on `stderr`.

The Seafile ignore file is **`seafile-ignore.txt`** — no leading dot — and it is read from the **library root only**. Its patterns are root-anchored and use glib globs, where `*` crosses `/` and a trailing `/` matches a folder and everything beneath it. It is **not retroactive**: a file already synced is not removed by adding a pattern.

### 4.8 Configuration

All behavioural settings resolve through one `RemoteConfig.load()`, so every command reads the same values:

| Key                        | Default | Meaning                                                           |
| -------------------------- | ------- | ----------------------------------------------------------------- |
| `seafile.gcthreshold`      | `20`    | Movable-pack count at which a push suggests `gc`, and below which it does nothing (§4.5) |
| `seafile.gcmaxpackmib`     | `1024`  | Largest pack written (`remote.<name>.seafilegcmaxpackmib` overrides it for one remote), in MiB (`--max-pack-size` for pushes, tail merges and full gc); packs at or above half of it are never moved by tail merge (§4.5) |
| `seafile.forcefilehost`    | `false` | Force the file-host header on uploads                             |
| `seafile.gittimeout`       | `300`   | Seconds one git subprocess may run (system/global scope or environment only) |


Implausible values — a sub-1 threshold, a non-positive git ceiling — fall back to the documented defaults **with a warning**, rather than defeating the mechanism silently.

**Scopes.** The tuning keys read every git config scope, a repository's own `.git/config` included, and that is deliberate: their reach is the checkout that set them. `seafile.gcthreshold` says only when a push suggests `gc`, and `seafile.gcmaxpackmib` how large a pack is written: neither can lose content (an over-cap upload fails loudly and pushes add packs only, and any deletion a cleanup performs is gated on proving its replacement, §4.5). The restricted key is different in kind, because it protects something the repository itself must not control: `seafile.gittimeout` bounds a wedged git child that would otherwise hold a command open for *every* client. There is no lock in format 2 and no lease to shorten: the keys of the removed lock (`seafile.locklease`, `seafile.locktimeout`, `seafile.locksettle`) are ignored, and `git-remote-seafile doctor` says so when one is still set.

### 4.9 Module Map

| Module                               | Responsibility                                                                                                                                                        |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `url.py`                             | Seafile URL parsing, scheme extraction, port normalization, path validation (`parse_seafile_url`, `SeafileURL`)                                                       |
| `config.py`                          | Git configuration resolution with typed structured defaults (`RemoteConfig`)                                                                                          |
| `client.py`                          | Seafile Web API client, token discovery, server-time estimation                                                                                                       |
| `refs.py` | Ref name rules, and the refs of the old layout (what `upgrade` reads) |
| `packs.py`                           | Remote packfile discovery, streaming download, integrity verification, atomic installation (`fetch_and_install_pack`, `check_remote_has_packs`, `is_valid_pack_name`) |
| `later.py` | What says that a later version wrote a file: its version, the first bytes of its compression (§4.4) |
| `repolog.py`, `remote2.py` | The log: encode and decode, read, write-once commit with read-back, the rollback memory (§4.4) |
| `gc2.py`, `lists2.py` | `gc`: forget, sweep, merge, `--full`; the retired lists (§4.5) |
| `repair2.py`, `doctor2.py`, `upgrade2.py`, `fence2.py`, `push2.py` | `repair` (adds only), the log checks of `doctor`, `upgrade` and the fence it leaves, the push decision and upload (§4.4) |
| `payload2.py`, `freshcopy.py`, `numbering.py`, `listing.py` | Large files and their indexes; copies to unused names; how the server numbers a taken name; a listing as proof (§4.4) |
| `client_base.py`, `client_credentials.py`, `client_dirs.py`, `client_files.py`, `client_host.py` | Parts of `client.py`: errors, where the token comes from (with `gitcred.py`), folders, files, their types |
| `report.py`, `still.py`, `units.py` | What a command says and its exit code; the "still working" line at a terminal; how sizes are written |
| `children.py`, `scratch.py`, `appdirs.py` | Starting and stopping child processes; the scratch repository of `gc`, `repair` and `upgrade`; where files are kept on this machine |
| `servertest.py`, `backup.py`, `upgrade_all.py` | The test of the server before a repository relies on it; the copy `upgrade` makes first; `upgrade --all` |
| `lfs.py`                             | Git LFS custom transfer agent                                                                                                                                         |
| `safety.py`                          | Pre-flight guardrails and synced-library discovery                                                                                                                    |
| `git_util.py`                        | Git plumbing wrappers, shallow/promisor probing, `merge-base` ancestry                                                                                                |
| `helper.py`                          | The remote-helper protocol handler (`capabilities`, `list`, `push`, `fetch`)                                                                                          |
| `cli.py`                             | Subcommand dispatch and stdio discipline                                                                                                                              |
| `login.py`                           | `login`: password to API token, saved owner-only; the only code that writes a credential |
| `library_setup.py`                   | `doctor --create-library` / `--set-history`: library creation and the history finding |
| `lfs_setup.py`                       | `lfs-setup`: the four Git LFS settings from the repository's own `seafile://` remote |
| `settings_report.py`                 | `config`: every behavioural setting, its value and its source |
| `diagnose.py`                        | `doctor`'s server checks (conflict walk, upload-limit probe) and the body-limit classification the push uses to split a pack |
| `seafile_paths.py`, `sqlite_read.py` | Desktop client discovery and read-only SQLite access                                                                                                                  |

### 4.10 The Snapshot Complement

A commit carries only what `.gitignore` permits, so the snapshot tool (`git seafile-snapshot`, `git_remote_seafile/snapshot/`) captures what a commit structurally cannot: the whole tree, including ignored files, into a separate **vault** repository whose `--work-tree` is the source. It is deliberately not a subcommand — it does not extend the protocol and imports nothing from `git_remote_seafile` unconditionally.

Its invariants are stated in §3.4; the full design — the vault, byte-exactness enforcement, restore verification, the cost model, and the options it refuses — is in [SNAPSHOT.md](SNAPSHOT.md), which is the authoritative write-up. Since 0.9.1 a nested repository is captured as its files (not its `.git`), since 0.9.2 the modification times of git-stored files travel in `.seafile-payload/mtimes.json`, and large immutable files are stored by hash outside git (payload mode, [PAYLOAD.md](PAYLOAD.md)). A directory the tool cannot read stops the run rather than leaving a hole: `git add` only warns about one.

The vault's object store is maintained on the same tiered principle as §4.5, but locally Git performs the mechanics natively:

- **Report only (`maintain`)**: loose vs packed bytes, free space, whether a repack would fit. No changes.
- **Automatic incremental**: after each snapshot commit (before push), best-effort — it may fail without failing the snapshot — `git repack -d` + `git prune` packs only the loose tier once accumulated loose data passes ~256 MiB (an object-count trigger is git's own `gc --auto`, which the tool's `git fetch` launches); existing packs are untouched but serve as delta bases. Unreachable objects stay loose, so prune can still delete them: dead space is never sealed into a pack. Frequency self-regulates (a small-delta repo repacks rarely), and the free-space check scales with the loose size, not the store.
- **Manual full (`--full-repack`)**: `git repack -ad` + prune → one consolidated pack. Only after large deletions or ref rewrites (to reclaim space) or when local pack count has grown high.

Object *storage* is a per-repository write-time policy, orthogonal to both tiers. Two costs scale with raw bytes and buy nothing on data that neither compresses nor deltifies: deflate during staging, and the delta search in `pack-objects` (the helper's push, and the vault's own `gc --auto`) over every blob below `core.bigFileThreshold`. The tool therefore samples the tree once before the first staging and, for a large incompressible payload, sets `core.compression=0` and `core.bigFileThreshold=50m` in the vault's own config (the *raw profile*; `snapshot.profile` remembers the decision, a vault that grew past 2 GiB is sampled again per doubling, before that run stages). Both settings are encoding/packing strategy, never content, so they can be flipped at any time.

---

## 5. Failure Model

Every failure the helper can detect maps to exactly one of three responses. The distinction is deliberate: treating a warning as a failure reports good work as broken, and treating a failure as a warning is how data is lost.

| Response                                   | When                                                               | Examples                                                                                                                                                                                            |
| ------------------------------------------ | ------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Fail closed** (abort, non-zero)          | The safe state cannot be proven                                    | Remote pack failed to download or verify; a listing error during ref discovery; a state file that is listed but cannot be read; the server's edition cannot be read when it decides who may compact; the consolidated upload could not be verified; the log has a gap, a wrong parent or an unknown format; the repository was put back to an earlier state; a safety check trips |
| **Fail loud** (report as a protocol error) | A race was lost or a write contradicted                            | Another writer took the entry → `error <dst> fetch first`; fast-forward violation → `error <dst> non-fast-forward`; ownership fence fails → the state-specific message from §4.4                           |
| **Warn and continue**                      | The operation succeeded, but a check could not settle the question | A probe that cannot settle its question; unknown directory-entry types and malformed LFS JSON lines; implausible config value → documented default used           |

Specific mappings worth stating:

- **Deleting a ref that does not exist** is reported as git's own `remote ref does not exist`, as it is for any remote, and `--dry-run` says the same: both judge it against the newest entry of the log, and a delete of a ref that moved since it was listed is refused.
- **Errors propagate as exceptions, never as process exits.** The library raises a typed error — `SeafileClientNotFoundError` and friends — and `cli.py` is the only layer that turns one into an exit code and a message. A library that called `sys.exit` directly would terminate before the message was chosen, which is how a subcommand ends up reporting `UnboundLocalError` instead of the failure that actually happened.
- **A ref may not sit inside another** (`a` and `a/b`), within one push or across writers: the push is refused per ref, and `commit` refuses such an entry from any writer. A bare `push :refs/heads/` is refused rather than deleting every branch.
- **A `gc` that cannot read and hash-check a list** forgets and sweeps nothing in that run and exits non-zero; an entry that could not be read back stops the deletes that follow it.
- **A log that cannot be read is never read as an empty repository.** The newest entry that cannot be decoded and hash-checked, a gap, or a list that does not match its hash is an error.
- **A landed push is never reported rejected.** An entry counts when it reads back as the writer's own bytes; when that cannot be told, the push says the outcome is unknown and to look before running it again.
- **A remote named like a subcommand** (`gc`, `test`, `unlock`) is routed to the helper when git is driving it: `GIT_DIR` set, stdin not a terminal, and the protocol's first word waiting on it. A person at a terminal, or a hook, still gets the subcommand.
- **A pack the server refuses is split, not resent as it was.** An upload that fails with HTTP 413, or on the connection for a body of 8 MiB or more, removes the files that attempt uploaded (pack names are content hashes, so the retry's differ), halves the pack cap and rebuilds, at most six times and never below 4 MiB. The lease is renewed throughout and a lost lease aborts as before. After a 413 four fifths of the cap that worked is written to the repository's `seafile.gcmaxpackmib` (a real nginx limited to 48 MiB took 32 MiB packs and refuses near 45, so the cap itself is not safe to keep); a bare reset is retried but not remembered, since it may have been the network. The cap is kept per remote (`remote.<name>.seafilegcmaxpackmib`, read before `seafile.gcmaxpackmib`): a refusal is one server's proxy, and the repository-wide key would also lower another remote's cap and its tail merge's frozen-pack line; a push by URL has no remote name and keeps nothing. Exhausted, the push fails with the server's own error and no ref was written (`helper._upload_push_pack`; `tests/test_e2e_pack_split.py` drives it through git).
- **An error a second try cannot change is not retried.** A library that does not exist, a token refused while listing libraries and an encrypted library are `SeafilePermanentError`; the ref listing's single retry (for a directory that vanished between two requests) skips them.
- **A connection that dies is a `SeafileAPIError`, whenever it dies.** `SeafileConnectionError` is raised for a request that fails and for a streamed body cut short (a reset, a chunked body that ends early), so the handlers written for `SeafileAPIError` (the listing's single retry, the cleanups, the pack download) see both; it is also a `requests.RequestException`. Its text names the method and the path or the link's origin, never the query or a token.
- **A library at its quota cannot be cleaned up with this tool.** Every operation that frees space first uploads a file (`gc`'s log entry and lists; `payload gc --payload-delete`'s entry and lists), and a full library is expected to refuse uploads, so free space in the web UI first. What a full library answers to the log entry's upload is **unmeasured** (review 9fe723f, fable-A2); the message is whatever the server says.
- **A stale cached library id is not detected** (`SeafileClient.get_repo_id`). A cache hit is served without a request, so a library deleted server-side since the last lookup fails later, at the point of use, with the server's error rather than a clean not-found. This is a known limitation (§7), not an oversight: the revalidation that existed briefly cost a listing fetch on every lookup.
- **A malformed port is an invalid URL, on every path.** `parse_seafile_url` and `normalize_netloc()` both report `invalid port '<value>'` and name the URL, rather than letting urllib's bare `ValueError` escape — that message mentions neither the URL nor the fact that the fault is a *URL* fault, which sends the reader looking at the server. The guarded read is on the credential, transfer-session and URL-adjustment paths.
- **An empty remote is not necessarily a new one.** A path with no log but with files of the old layout, or with folders an upgrade moved aside, is said to need `upgrade`; it is never advertised as empty.
- **An empty remote has no inferable object format.** The first push assumes the local repository's format and records it in the entry; every later push compares it with the local one — a SHA-1 push into a SHA-256 repository (or the reverse) is refused (review 06cc623).
- **A short download is a failure.** `Content-Length` is compared against the bytes actually written, and a mismatch raises. Returning success because the HTTP layer did is the shape of failure this project treats as the worst kind: a packfile that is quietly incomplete is a corrupt object store, found later and far from the cause.
- **"Cannot tell" is never answered as "does not exist".** `dir_exists()` returns `False` only for an explicit 404 and raises otherwise, which is what `list_dir()` beside it already did for anything that is not 200 or 404. A transient 5xx used to read as an absent directory, and the ref-pruning path acted on that reading; it now stops the loop instead of deleting a parent. `mkdir_p` likewise aborts with the client's own message rather than proceeding to attempt a creation it cannot confirm. The one narrowing of a non-404 answer into "absent" is the Pro rule of §4.3 item 5, and it rests on a 404 from the listing, not on the file read's status. The reverse holds for a push: a ref that reads as absent (its file host answered 404 for that file, or served an empty body) but that the ref directory still lists is not treated as a new branch -- skipping the ancestry check would replace it with unrelated history -- and the update is refused naming `git-remote-seafile doctor`; so is one whose folder cannot be listed twice running, since "cannot tell" is not "not there". A plain `--force` still overwrites, because that is what it asks for. The same rule holds for every state file whose absence decides something: `HEAD` (a push sets it only when the folder does not list it), the payload's `gc-seen.json` and `gc-pending.json` (a listed marker that cannot be read stops the run). They are read through one reader, `read_listed_text`/`read_listed_bytes` in `client.py`, and a test lists every raw read left with the reason its "absent" is safe.
- **A refusal names the permissions.** A 403 on listing, checking or creating a folder, or on an upload link, ends with what it means (`This account may not see here` / `write here`, and that a folder permission applies below it): on a push the message starts with whatever the helper was doing -- usually taking the lock -- which otherwise points the reader at the lock.
- **A server time that was never learned is announced.** `get_server_time()` still falls back to the local clock when no `Date` header has been seen — a server that sends no date must not stop a command — but it now says so once on `stderr`, and the holds that decide when a retired file may be deleted (§4.5) are never ended by a clock that was not measured.

---

## 6. Security & Threat Model

This section states what the *protocol* assumes and defends against. Deployment policy — where credentials live, how to configure TLS for a self-signed instance, and how to report a vulnerability — is in [SECURITY.md](SECURITY.md).

### 6.1 Assets

- **Repository contents and history.** The helper's product is the only copy of a repository in some deployments.
- **Seafile credentials.** A token grants whatever the account grants, across every library the account can see — not merely the one repository being pushed to.

### 6.2 Trust boundaries

- **The Seafile server is trusted with content and credentials.** A push sends repository contents to it in the clear over the API (transport encryption notwithstanding); there is no client-side encryption. The helper is not `git-remote-gcrypt`.
- **The remote URL is not trusted.** It arrives from configuration or the command line, and the credentials the helper will attach to it are chosen by matching the host, so a URL is an input that can redirect credentials if the matching is loose.
- **A repository's contents are not trusted.** Packfiles and index files from a remote are validated (`verify-pack`, size checks, name regexes) before they are installed locally, because a repository may be shared with someone hostile.
- **The log is not a security boundary.** Entries are readable by anyone with access to the library. They hold ref names, object ids, pack names and hashes, and a nonce: no token, user or machine. Do not treat the repository folder as private from other users of the library.

### 6.3 Threats and mitigations

| Threat                                                        | Mitigation                                                                                                                                              |
| ------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Credentials sent to an unintended host via a crafted URL      | Tokens are adopted only when the URL's host matches the credential's scope; a token sent to a plain-HTTP non-loopback destination is **warned about on every adoption, not refused** (see [SECURITY.md](SECURITY.md)) |
| A launcher that puts the current directory on `sys.path`      | Launchers invoke Python with `-I` (isolated mode) so a file in the working directory cannot shadow an import                                            |
| A malicious packfile or index installed locally               | Strict name regexes; `verify-pack`; size verified against the directory listing; local regeneration of a bad index                                   |
| A hostile or buggy server answering `2xx` for a failed upload | gc re-lists the remote pack directory and requires every new file at its expected size before deleting anything (§4.5); a push does the same before any ref names the pack (§4.1) |
| A returned transfer link that picks who gets the account token | The origin is compared with the parser the connection uses (urllib3), and a link whose authority holds a backslash, userinfo or a control character is refused; the file session carries no token for another host |
| A transfer token in an error message                          | Transfer failures are raised as an error that names only the origin plus what the file host said, cleaned (one printable line, 200 characters, the link's path and query and the account token removed: `SeafileClient._said`); the request path (a bearer token) never reaches stderr or an `error` line; URL passwords go through `mask_url` |
| A remote pack that is the case-twin of a local one            | Pack names are accepted only in lowercase; a backslash in a `seafile://` path is refused (it bypassed the working-tree collision guard)                 |
| A planted multi-megabyte log entry or text file | Oversized entries are refused. Writers check encoded entry and list sizes before upload. Text files declared over 16 MiB are refused. |
| A stale writer, or two writers at once                        | Write-once names and a read-back: only the writer whose bytes are stored wins; deletes follow an entry that no longer names the file (§4.4, §4.5)      |
| Information disclosure through the log                        | Documented as readable; it holds no secret (§4.4)                                                                                                        |
| A silently truncated backup                                   | The snapshot tool's excludes are opt-in and named; an omitted file is never silent (but a pipe, socket or device node cannot be stored and is skipped without a note: SNAPSHOT.md section 4, "Exclusions are never silent")                                                                    |

### 6.4 What this design does not protect against

- **A malicious server operator.** They hold the content and can serve anything; validation catches a corrupted pack, not a deliberately crafted history.
- **A compromised account.** A second client using the same credentials is not distinguishable from the first.
- **An attacker with library write access.** They can delete files or write entries that look valid; the log is hash-checked, not signed. A clone that has seen a newer entry refuses an older state.
- **Transport downgrade.** The helper does not force HTTPS; a `seafile://` URL without an explicit scheme is resolved by the rules in §4.3, and a plain-HTTP remote is the user's choice. TLS configuration is environmental (see [SECURITY.md](SECURITY.md)).

---

## 7. Non-Goals

Explicitly out of scope, with the reason, so a reader does not infer an intention that is not there. The user-facing consequences of these and of the measured server limits are collected in [USER_GUIDE.md](USER_GUIDE.md) §14, "Known Limitations and What They Mean for You".

- **A true mutex.** Seafile offers no atomic create-if-absent, no compare-and-swap, and no server-enforced lock on Community Edition. No arrangement of files and clocks provides mutual exclusion on such storage, so none is attempted: correctness rests on write-once names and read-back (§3.3), the answer the earlier lock designs approached.
- **A server-side lock dependency.** Seafile Pro's file-lock API exists, but it is Pro-only, the lock owner is the Seafile *user* rather than the machine — so for the common single-account, several-machines scenario it fences nobody — and it would require a patched server on CE. It may become an optional probed capability; it will not become a requirement.
- **Client-side encryption.** Use `git-remote-gcrypt` in front of this helper if that is the requirement.
- **`--depth` and `--filter`.** Not implemented; a shallow or partial clone is a full one, and a note says so. The helper never *creates* such a repository, and the fetch-skip guard exists only for a repository that is shallow or partial for another reason (§4.1).
- **`--atomic`.** Supported from 0.12: the helper accepts `option atomic true`, and when any ref of the push is refused it writes no entry and answers every ref with an error (`push2._fail_all`). Before 0.12 it was refused, because refs were written one at a time.
- **Signed pushes and general push options.** Not implemented; the one option the helper takes is the snapshot tool's hand-over of its large-file index (`-o seafile-payload-index=...`).
- **Peeled tags (`^{}`).** Not advertised; an annotated tag appears as its tag-object SHA. Git copes; `ls-remote --tags` output has not been compared against a native remote.
- **Bare vaults.** The snapshot tool's vault is a working repository with a `--work-tree`. `git init --bare` re-shapes `--git-dir`, the tests, the documentation and `restore`; it is a deliberate revisit, not an oversight.
- **Server storage reclamation.** Removing a pack from a repository does not free blocks on the Seafile backend; that is `seaf-gc` and the administrator's retention policy.
- **A full repository health command.** `doctor <url>` checks the log, its lists and the packfiles; it is not a `git fsck` of everything a repository holds ([RUNBOOK.md](RUNBOOK.md) has the manual procedures).

---

## 8. Upstream Integration Path for Haiwen / Seafile

To incorporate this capability into the official Seafile ecosystem:

1. **Repository Home**: Hosted at `tkittich/git-remote-seafile`; can be adopted upstream as `haiwen/git-remote-seafile` or bundled within official client distributions.
2. **Packaging**: This repository ships wheel and sdist assets on each GitHub Release; PyPI publication is deferred to the official Seafile repository once the code is merged upstream, alongside (or instead of) bundling into Seafile Windows/macOS client installers.
3. **Desktop Applet Integration**: A proposed Qt patch is included in `contrib/seafile-client-context-menu.patch`, adding a *"Copy Git Remote URL"* action to the Seafile desktop applet's right-click context menu. It targets the client's `repo-tree-view`, and its blob ids and hunk headers are placeholders rather than a patch that applies to any real checkout — treat it as documentation of the intended change, not as a patch to apply.

---

## 9. Acknowledgments & Prior Art

`git-remote-seafile` draws technical inspiration and design patterns from:

- [git-remote-dropbox](https://github.com/anishathalye/git-remote-dropbox) by Anish Athalye: Pioneered transparent Git packfile transport and cooperative lockfiles over cloud file storage APIs.
- [git-remote-gcrypt](https://spwhitton.name/tech/code/git-remote-gcrypt/) by Joey Hess: Pioneered decentralized, encrypted, push-to-anything Git remotes.
- [git-remote-s3](https://github.com/jason-riddle/git-remote-s3): Git remote helper for Amazon S3 object stores.
- [Git Remote Helpers Protocol Specification](https://git-scm.com/docs/git-remote-helpers): The bidirectional stdio protocol defined by core Git (`git-remote-helpers(7)`).
- [Git LFS Custom Transfer Agent Protocol](https://github.com/git-lfs/git-lfs/blob/main/docs/custom-transfers.md): The official specification for custom Git LFS transport agents.
- [Seafile Web API v2](https://manual.seafile.com/develop/web_api_v2/): The REST API provided by Seafile Ltd.

---

## 10. AI Disclosure & Authorship

See [AI Disclosure & Authorship](README.md#ai-disclosure--authorship) in the README.
