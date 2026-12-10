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

### 2.2 The Windows Dilemma: Same-Second Edits & Mandatory File Locks

On Windows systems, desktop syncing of active code introduces additional OS-level failure modes:

1. **1-Second `mtime` Truncation ("Racy Sync")**:  
   Seafile's index format (`common/index/index.c`, adapted from Git's internal directory cache) tracks modification timestamps in integer seconds (`ce_mtime.sec`). Standard Windows CRT file stats truncate `st_mtime` to whole seconds. If an automated script, compiler, or Git command modifies a file multiple times within the **same second** without altering the byte length:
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

- **The remote layout is bare-like and nothing else is assumed to exist.** `HEAD`, `refs/heads/*`, `refs/tags/*`, `objects/pack/`, and the lock directory. A repository is readable by any client that follows the layout, without a local database.
- **Every remote-supplied name is validated before use.** Packfile names must match a strict regex; ref names must satisfy the rules of `git check-ref-format` as measured, not as assumed.
- **Refs are the only source of truth.** The helper keeps no cache of remote state between invocations. This costs efficiency (§7) and buys the property that two machines cannot disagree about the remote because of stale local state. One record is kept, and it is a safety net, never a source: `<git-dir>/seafile-advertised/<remote>` holds what the remote last advertised, only where git set `GIT_DIR`, so that a `--prune` fetch against an advertisement that is suddenly empty is refused instead of deleting every tracking ref (ROADMAP Z27). Nothing is ever read from it to decide what the remote holds; a remote emptied on purpose is synchronised by deleting the file the message names.

### 3.3 Concurrency

- **The lock is advisory, and is never what makes a write safe.** Seafile exposes no atomic server-side primitive — `replace=1` is last-writer-wins and `replace=0` renames rather than failing — so no scheme built from files and clocks can provide true mutual exclusion. The lock reduces contention. An existing ref is protected by the server's conditional update (`update-api?head=`, §3.4), which does not depend on it; creating a ref is protected by `replace=0`; deleting one has only the lock.
- **Time decides who waits, never who holds.** A ticket's grant marker ranks it; a clock estimate may only break ties among ungranted peers, and never overrides a granted holder (§4.4).
- **Every destructive step re-proves ownership immediately before it acts** — before a ref is written, before each individual packfile is deleted, and before the empty folders a failed ref write made are removed (a lease that is lost or unknown leaves them). The two cleanups of a push's own upload (a refused attempt, a failed size verification) delete only names that push posted, and each needs the lease too (a lost or unknown lease leaves the file and names it). (Its own ticket on every step; the queue from a scan at most a second old, §4.4.)
- **A lost race is loud.** Where a check and a write cannot be made atomic, the write is followed by a read-back, and a mismatch is reported as a failure rather than assumed to be success.
- **No external command runs unbounded.** Every `git` invocation is bounded by a wall-clock ceiling, and a timeout is a failure rather than a silent truncation. The bound protects the lease as much as the run: a wedged `git repack` or `index-pack` inside `gc` would otherwise hold the remote lock open past its expiry, at which point another client lawfully takes over (§4.4). The ceiling is raisable, but only from a scope the repository cannot reach — `SEAFILE_GIT_TIMEOUT`, or `seafile.gittimeout` in the system or global git config (§4.8) — because a repository must not be able to raise the ceiling that protects its own concurrency guarantee. The default is deliberately short of what a multi-GB repository needs; the machine owner, not the repository, is who raises it.

### 3.4 Data safety

- **Nothing is deleted until its replacement is proven present.** The consolidated packfiles must be listed back at their expected sizes before any superseded pack is removed (§4.5).
- **A refusal beats a guess.** Configuration that is contradictory, a remote that cannot be read, a probe that cannot answer — each is an error, not a default. The recurring failure this prevents is the silent one. The exception is a numeric tuning key (§4.8): an implausible value falls back to the documented default with a warning, because a typo in a timeout must not stop a push that would have worked.
- **Ambiguity is reported, never resolved silently.** The snapshot tool's excludes are opt-in for exactly this reason: `node_modules` is reproducible, `.env` is not, and the tool cannot tell them apart.
- **The source tree of a capture is read-only.** The snapshot tool's vault is a *second* repository whose work-tree is the source; the source's index and refs are never written (§4.10).

### 3.5 Adaptation

The tools run on a laptop's NVMe drive, a spinning disk, a VPN and a Seafile behind a proxy with a body limit nobody wrote down. A constant tuned on one of them is wrong on the next, so:

- **Measure the machine; do not assume it.** What depends on the disk, the link or the server (how many writers, how big a pack, whether to deflate, which files travel as payload) is chosen from a measurement taken during the run. A constant survives only as a ceiling, a first guess, or the answer when nothing can be measured. Where this already holds: the compression sample (`40_profile.py`), the link probe behind `--payload-min-size=auto`, the pack cap halved when an upload is refused, the sliding stall limit, the writer ramp in staging (`69_prewrite.py`) the payload hashing ramp (`67_hashing.py`) and the upload ramp (`68_climb.py`: the one search both use, with patience for a shelf in the curve and a halving when the server pushes back).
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
    Helper->>API: GET /refs/heads/ and /refs/tags/
    API-->>Helper: JSON directory listing and ref SHAs
    Helper->>Git: :object-format [sha1|sha256]<br/>[sha] refs/heads/main<br/>@refs/heads/main HEAD

    Note over Git,Helper: Push Transaction
    Git->>Helper: push refs/heads/main:refs/heads/main
    Helper->>Helper: acquire the advisory lock
    Helper->>Helper: wait one settlement window, re-scan
    Helper->>API: GET refs/heads/main (post-lock re-read)
    Helper->>API: GET refs/heads/ and refs/tags/ (what the remote holds now)
    Helper->>Helper: git pack-objects (stage to disk under .git)
    Helper->>API: GET upload-link for objects/pack/
    API-->>Helper: temporary upload URL
    Helper->>API: POST pack-[sha].pack and pack-[sha].idx
    Helper->>API: GET objects/pack/ (every file listed at its local size)
    Helper->>Helper: verify the lease, per ref
    Helper->>API: GET refs/heads/main (final CAS read)
    Helper->>API: POST refs/heads/main (new commit SHA)
    Helper->>API: GET refs/heads/main (read-back)
    Helper->>Git: ok refs/heads/main
```


**Capability matrix.** What the helper advertises and what it deliberately does not:

| Feature | Status | Notes |
| --- | --- | --- |
| `fetch`, `push` | Advertised | Pack-based; refs are plain files (§4.2) |
| `option object-format` | Advertised | The format is reported from the refs themselves; an explicit algorithm is accepted and the remote's real format wins. The bare form (no value), which Git 2.34 to 2.36 send and which they require `ok` to, is accepted too |
| `option dry-run` | Accepted | `git push --dry-run` reports without a lock or a write |
| `option cas <ref>:<sha>` | Accepted | `git push --force-with-lease`. A push over a lease may rewrite history, but only over the value the user saw (an all-zero id, which is what git sends, or an empty value means "must not exist"); otherwise `stale info`. Updates, deletions and `--dry-run`. Git C-quotes the value for a non-ASCII name; it is unquoted. A value not of that shape is `unsupported`, and since Git ignores that reply, the push that follows is refused |
| `option force-if-includes true` | Accepted | Git makes the check itself before it sends a push line; it only requires the helper not to object |
| `option progress`, `option verbosity` | Accepted | No effect |
| any other `option` | `unsupported` | Git then proceeds without it, silently; where that drops something the user asked for (`depth`, `deepen-since`, `deepen-not`, `deepen-relative`, `filter`, `refetch`, `family`) the helper prints a `Note:` |
| Atomic push (`--atomic`) | Not supported | There is no multi-ref transaction on a file store; refs are written one at a time under the lock, each read back |
| Push options (`-o`), `followtags`, signed pushes | Not supported | Not advertised, so git refuses them up front |
| Peeled tag lines (`^{}`) | Not advertised | Git peels locally after fetching the objects |
| `stateless-connect`, `import`/`export` | Not supported | Packs are transferred whole, not negotiated |

An existing ref is written with the one conditional write Seafile has, `update-api?head=<commit>`: the library's head commit is read first, and the server replaces the file only if it still holds what it held at that commit. Otherwise theirs stays at the name, ours is stored beside it as a conflict copy, and the answer is 200 all the same, so an update is `ok` only once the ref is read back with our commit (a read that fails or finds nothing is an error, "may or may not have been updated"). This does not depend on the lock: a push stalled past its lease cannot overwrite the push that took over (measured on CE 13.0.29 with the C and the Go file server, and on Pro; the loss it prevents was reproduced on Pro). A ref deleted since that commit is created again, and there is no conditional delete. A deletion therefore compares the ref, under the lock, with the value `list` showed git, and is refused if it moved (a plain git server does the same with the old value a deletion names); only a request that reaches the server late escapes that. The sequence is: re-read the destination ref *after* the lock is taken (bypassing the pre-lock `list` cache), verify the fresh SHA is an ancestor of the local commit (`git merge-base --is-ancestor`), read **every** remote ref again under the lock and build the pack excluding only the objects those *current* tips cover (the listing `list` produced is from before the lock: a branch deleted and compacted away in the window would otherwise take its unique commits with it while the new ref names them; if the refs cannot be read the pack carries everything), upload the pack and **list the pack directory to prove every file landed at its local size** before any ref names it (a name the remote already held is not sent again only when it is held at the size this push would send, and it is proven in the same listing; at another size the upload goes over it, review 134c8af, fable-G0.1), verify the lease again before *each* ref (a long multi-ref push can outlive its lease), re-read the ref one final time immediately before writing, write it (conditionally, as above), and then read it back. A mismatch is reported as `error <dst> fetch first` rather than `ok`. One case the condition does not cover: a holder suspended between its last fence and the write (a closed laptop, a paused VM) can resume after another client deleted the ref and bring it back. The lease is therefore proven again **after** the ref is written (and after a delete), and a lost lease is reported as `error <dst> the lock was lost while this ref was being written` instead of `ok` (the ref may then hold this push, and the push it replaced is then only in that client's clone until it pushes again; fetch, check, push again). It catches every suspension long enough for the lease to be reaped. A lease that cannot be *proven* either way (`LEASE_UNKNOWN`: the ticket could not be read or rewritten) after a write that was read back is a transport failure, not evidence of a takeover -- a reaped ticket reads as lost, not unknown, because a queue scan that fails still reads the client's own ticket before answering (review 06cc623: it answered UNKNOWN without asking); and once this machine's own clocks say the lease has run out since it was last proven -- the monotonic clock, or the wall clock recorded at the same moment, whichever shows the larger age, because the monotonic clock stops while the machine is suspended on Linux and macOS (ROADMAP AA11) -- UNKNOWN is reported as LOST, since a takeover is then possible and nothing rules it out (a wall clock stepped forward by a lease or more does the same to a healthy lease, so a ref that was written and read back is then reported as an error, not a warning; only UNKNOWN is converted, HELD never is, and a backward step cannot shorten the age: the conservative direction, review 9fe723f, fable-A3) -- so within the lease it is reported `ok` with a `Warning:` on stderr, the same rule as an unverifiable read-back. Covered by `test_a_lease_lost_while_the_ref_was_written_is_not_reported_ok` and its deletion twin; the suspension itself has not been reproduced against the stub. It is, however, kept short: the ref write is a single attempt with a 20-second reply timeout (`REF_WRITE_READ_TIMEOUT_SECONDS`), not the three attempts and ten minutes a pack upload gets. A resend of a new ref or a forced write after a timeout could land after a competitor's, so a write that gets no answer is reported as unknown (`the ref may or may not have been written and the write was not resent`) and the user fetches and pushes again. What stays open is a request the server already holds and applies late, which no client can recall.

Two details of the write itself are easy to get wrong and are therefore explicit here:

- **A new ref is uploaded into its parent directory** with `replace=0`: `refs/heads/main` is created by uploading a file named `main` to `/…/refs/heads/`, and a name taken meanwhile leaves `main (1)`, which the read-back reports. An existing ref is updated at its path (`target_file`).
- **For a new ref, a read that cannot settle the question is a warning, not a failure.** `None` from the read-back, or a transport error, means the write is *unverified*; the upload already returned success. For an update it is an error, because a refused update also returns success.

Fetch and enumeration details:

- **Ref enumeration is concurrent** (`ThreadPoolExecutor(max_workers=8)`) with a deterministic alphabetical sort on output, so wire-protocol ordering is stable while latency on many-ref repositories drops.
- **Smart pack fetch filtering** (`filter_existing_objects`): if every requested commit already exists locally, the pack download is skipped entirely. This is only sound when object presence implies object *completeness*, which holds for a full clone and not for a shallow or partial one. `objects_may_be_incomplete()` withholds the skip when `git rev-parse --is-shallow-repository` is true, a promisor remote is configured, or the repository borrows objects (`objects/info/alternates`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`: the tips can resolve through another store, and a skip would leave this clone depending on it), and the probe fails safe: if it cannot answer, the pack is fetched. Note that the helper never *creates* such a repository — it implements neither Git's `depth` nor `filter` option — so the guard exists for a repository that is shallow or partial for some other reason (§7).
- **`fetch_pack_artifact` owns the stream → capped-fallback → size-verify pattern** shared by fetch and gc, so gc's index downloads gain the size check fetch already had. The in-memory fallback is capped at the size the listing gave, or at 16 MB when it gave none (a hostile body behind a small listing is refused, not buffered), and errors are surfaced to `stderr`.
- **A listed pack that 404s at download is re-listed once and retried** (`ListedPackVanishedError`). A concurrent gc merges and removes the pack between the listing and the GET; the fresh listing drops the dead name and names the merged replacement, whose objects cover what was lost. A second failure — and requested tips still missing after the retry — fails the fetch loudly: a scheduled fetch that cannot serve its refs must say so rather than return half a repository, and the failure names `test <url>` because the remaining causes (a proxy answering 404, a lost pack) need a human.
- **Pack installation** (`install_packfile`) **makes both publish targets writable before `os.replace`.** Git writes pack and index files `0444`; replacing a read-only *destination* fails on Windows, where POSIX needs only directory write permission. Where the destination is on the same volume, a staged pack is renamed rather than copied.
- **Multipart header parameters are sanitized**, and stream seek offsets are preserved, before any upload.
- **`--dry-run` is accepted rather than refused.** Git sends `option dry-run true` ahead of the push commands and *aborts* on `unsupported` (`fatal: helper seafile does not support dry-run`, exit 128), so accepting it is what makes the flag usable at all. The dry-run path reproduces the real path's four decisions — namespace, local ref, remote ref, fast-forward — and emits the same `ok`/`error` lines while taking no lock, building no packfile, and writing no ref. The lock is skipped deliberately: it is itself a side effect, and holding it would park a real push behind the settlement window to answer a question nobody will act on.
- **Object format is negotiated on the wire.** The helper advertises `option` and `object-format`, replies `ok` to `option object-format` in its documented forms (`true`, or an algorithm pin it advertises against rather than enforces), and emits `:object-format <alg>` during `list` by inspecting remote ref hash lengths — enabling native push and clone of SHA-256 repositories. For an empty remote the format is not inferable this way (§7).
- **UTF-8 and LF discipline is normalized at the CLI entry point** for every subcommand, so a Windows console's default encoding cannot corrupt a ref name mid-protocol.
- **Non-UTF-8 repository filenames are handled with `surrogateescape`** rather than crashing the listing.

### 4.2 Remote Repository Layout

**A ref never replaces a folder, nor a folder a ref.** Seafile's `replace=1` upload onto a folder replaces the folder with the file (haiwen/seafile#3130), and `mkdir` onto a file's name makes `<name> (1)`. So before a ref write the server is asked whether the ref's own path is a folder (anything but 404 refuses); a ref the server does not hold is written with `replace=0`; `mkdir_p` refuses over a file; and a push reports success only if no folder is listed where the ref should be. An empty folder whose name no ref can have (`solo (1)`) is ignored by readers. The question and the write are two requests: for an update, a folder made in between is still replaced.

Within the designated Seafile library (created via the Seafile Web UI, such as an unsynced dedicated library like `code`, or an ignored subfolder of a synced library), each Git repository is stored in a clean, bare-like layout:

```text
/<repo-path>/
├── HEAD                        <- Symbolic ref ("ref: refs/heads/main\n")
├── .git-lock.d/                <- Distributed ticket directory
│   └── <nonce>.json            <- Deterministic client lock ticket
├── refs/
│   ├── heads/
│   │   ├── main                <- Commit SHA ("3a8f94b15c...\n")
│   │   └── feature-auth        <- Commit SHA
│   └── tags/
│       └── v1.0.0
└── objects/
    └── pack/
        ├── pack-9a8f4c....pack <- Git binary packfile containing objects
        └── pack-9a8f4c....idx  <- Corresponding packfile index
```

Only `refs/heads` and `refs/tags` are treated as ref namespaces. Other refs — `refs/notes/*`, custom namespaces, Git's internal refs — are not advertised, not pushed, and not carried by a mirror push. A repository that depends on them should not be mirrored here.

`HEAD` is stored as a symbolic ref. The `set-head` subcommand rewrites it and reports the value it replaced, so changing a remote's default branch is observable rather than silent.

Ref names are validated against measured `git check-ref-format` behaviour rather than a guess: `@` is permitted *inside* a component (`refs/heads/@` is legal), while a bare whole-name `@` (the HEAD alias) and any `@{` sequence are rejected. That rule judges *components*, not the separator: `refs/heads/` and `refs/heads/a/` satisfy it, because it says nothing about a trailing slash. A push destination is therefore validated three times over — it must fall inside an advertised namespace, it must have no empty or trailing component, and it must satisfy the component rule. The middle check is the one with teeth: `refs/heads/` passes the other two, names a *namespace* rather than a ref, and a directory is a legal target for the delete endpoint — so a destination of `refs/heads/` would otherwise remove every branch in the repository. A ref such as `refs/heads/feature/auth` is stored as a directory containing a file, so a ref can be either a file or a directory on the remote — which is why deletion tries the file endpoint and falls back to the directory endpoint, and why deleting a nested ref prunes newly-empty parent directories up to `refs/heads` and evicts them from the client directory cache. Skipping that pruning is how directory/file ref conflicts are manufactured.

### 4.3 Seafile Web API (`/api2`) Surface

`git-remote-seafile` uses exclusively standard, stable endpoints:

1. **Authentication**: Reuses existing desktop client tokens (`Accounts` table in `accounts.db`) or token headers (`Authorization: Token <token>`). Precedence is documented in [USER_GUIDE.md](USER_GUIDE.md) §6 and [SECURITY.md](SECURITY.md). The token never follows a redirect out of the server's URL (its path included: a server under `/seafile` that redirects to another path of the same host gets no token there), and an upload answered with a redirect is an error, never re-sent to the new address (review 06cc623).
2. **Directory Listing**: `GET /api2/repos/{repo-id}/dir/?p=/{repo-path}/refs/heads/`
3. **Ref Reading**: `GET /api2/repos/{repo-id}/file/?p=/{repo-path}/refs/heads/{branch}`
4. **Packfile & Ref Upload**:
   - `GET /api2/repos/{repo-id}/upload-link/?p=/{repo-path}/objects/pack/`
   - `POST {upload-link}` with `multipart/form-data` and `replace=1`.
5. **Download Link**: `GET /api2/repos/{repo-id}/file/?p=/{repo-path}/{file}` returns a short-lived URL, which is then fetched directly. A 404 means the file is not there. **Seafile Professional answers a file under a folder that does not exist with 403** (one level missing, the same body as a real permission refusal) **or a 500 page** (two or more), where CE answers 404 (issue 6, measured on 13.0.29 for the owner and a shared user under every folder permission). The first push to a new path reads `HEAD` and the ref files before any folder exists, so after a 403 or 500 the client asks for the listing of the file's own folder: only a clean 404 there reads as "not there yet". Anything else -- another status, a folder that lists, a listing that fails, a file at the library root -- keeps the error, because a ref wrongly read as absent is a ref a push may overwrite. A `DELETE /file/` under a missing folder answers the same way on Pro; the helper only deletes inside folders it has just listed.
   - `GET /api2/repos/{repo-id}/update-link/?p={parent}`, then `POST {update-link}?head={commit}` with `target_file`: replaces an existing ref only if it still holds what it held at `{commit}` (the library's `head_commit_id`, read first). A refused update answers 200 like an accepted one and leaves a conflict copy.
6. **Branch Deletion**: `DELETE /api2/repos/{repo-id}/file/?p=/{repo-path}/refs/heads/{branch}`, falling back to `/dir/`. Seafile's `/file/` endpoint deletes both files and directories, while `/dir/` returns 404 for a file.
7. **Directory creation**: `POST /api2/repos/{repo-id}/dir/?p=...` with `operation=mkdir`, one level at a time after a `GET` that answers 404. Seafile's mkdir is **create-or-duplicate**: a name that exists, or that another client creates in the same moment, answers success and makes a numbered copy beside it, numbered before the last extension (`.git-lock.d` -> `.git-lock (1).d`, `pack` -> `pack (1)`; measured on CE 13.0.28 and Pro 13.0.29). Nothing addresses the copy -- every later request names the directory by path, and two clients racing a first push both queued in the one lock directory -- so the parent is listed before and after each creation, and an empty copy that the creation made appear is removed -- but only of a folder the helper or the snapshot tool lays out itself (`_LAYOUT_DIR_NAMES` in `client.py`: `.git-lock.d`, `refs`, `heads`, `tags`, `objects`, `pack`, `lfs`, `payload`, and the two-hex fan-out under `lfs/` and `objects/`). A folder a person names -- the repository's own path, a branch namespace such as `refs/heads/feature/`, a payload view -- may sit among their own files, so a copy of it is named in a `Warning:` and left. A copy that was there before (a person's own `app (1)`) is never touched, one that holds anything is named, not touched, and one another client already removed is not a failure. One folder of that kind is deleted on purpose: a nested ref's push makes `refs/heads/<dir>/` before it writes the ref, and when the write fails the folder is left empty, which makes every later listing of the refs refuse (measured on CE and Pro 13.0.29, ROADMAP AA10). The push notes which of those folders were absent before its upload and, if the write fails, deletes the empty ones, deepest first, under the lock; a folder that was already there, or that lists anything, is never touched.

The HTTP adapter's connection pool is widened so the concurrent ref requests above do not serialise behind a small pool. Hostnames and default ports are normalized before configuration and token lookups, so `seafile.example.com`, `seafile.example.com:443` and an explicit scheme do not become three different remote identities. An explicit port on the bare-host form is honoured rather than stripped (`:80` selects `http`, `:443` selects `https`, any other port keeps its number over `https`); and a non-numeric port is rejected as an invalid Seafile URL wherever the first segment is read as a host — `parse_seafile_url` and `normalize_netloc()` both name the port in the message, the latter through a guarded read rather than urllib's bare `ValueError`. In the bare form that needs a library and a path after the host (three segments): with fewer, `seafile://my.server:abc/repo` is read as a library called `my.server:abc` and fails later as "library not found".

Which of the first two path segments names the host is decided conservatively, because the `seafile://` form has no marker between them. A port or userinfo is treated as an instruction and always honoured; a bare dot is only a hint, and counts when the segment has the shape of a real hostname — dot-separated labels ending in an *alphabetic* label. A dotted *library* name therefore still works: `notes.v2` and `proj.2026` end in a numeric label, which no hostname can have, so `seafile://notes.v2/team/repo` is a library with a nested path. A name that is genuinely either way — `my.lib`, `files.local` — is read as a server, and the explicit-scheme form `seafile://https://<server>/my.lib/<path>` is how to say otherwise. Path segments are percent-decoded **before** they are split, so `%2F` cannot smuggle a separator past the `.`/`..` refusal.

#### 4.3.1 Compatibility matrix

The endpoints above are the documented v2 API. **The unit and end-to-end suites validate the helper against a stub**, which encodes the authors' beliefs about the server; **the real-server suite** (`tests/test_realserver.py`) checks those beliefs, and the container workflow (`.github/workflows/realserver.yml`) runs it against throwaway **CE and Pro** containers on `13.0-latest` with a second account (folder permissions, group-shared and group-owned libraries, two accounts racing a first push). CONTRIBUTING lists every measured difference between the stub and a server. The first real server exercised (Seafile CE 13.0.28, a scratch library, 2026-10-13) covered: the full push / clone / fetch / delete / `gc` / tail-merge / SHA-256 round trip, nine concurrent pushers through the lock, six concurrent pushers racing for one branch (exactly one wins; the rest are rejected non-fast-forward), and the API semantics the stub encodes (`DELETE /file/` removes directories, `DELETE /dir/` on a file is 404, `mkdir` of an existing directory is 201, a missing-file `DELETE` is 200, `Date` has one-second resolution, listing `mtime` is server-assigned integer seconds). The result that matters most is the one the stub could not have predicted: **concurrent same-path uploads silently produce `(SFConflict …)` copies** — see §3.3 and RUNBOOK §5.

| Component                              | Claimed support                | Evidence                                                                                                     |
| -------------------------------------- | ------------------------------ | ------------------------------------------------------------------------------------------------------------ |
| Seafile CE (Docker or bare)            | Supported, **tested**          | Exercised by hand on 13.0.28 and 13.0.29; the container workflow's CE leg (13.0.29, pinned by digest) runs weekly and before a release |
| Seafile Pro                            | Supported, **tested**          | No Pro-only call is made, but Pro answers differently: a file read or delete under a missing folder is 403 or a 500 page (§4.3, item 5), and folder permissions refuse with a bare 403. The real-server suite passed by hand against Pro 13.0.29, and the container workflow's Pro leg (public image, trial licence, pinned by digest) runs weekly and before a release. Not measured on Pro: the owner value of a group-owned library, an admin's view of a library it does not own, and anything above 5,100 entries in one folder; the owner guard reads `owner` and a group library's `owner_email` from the answers it was given, and 4.5 (who may compact) depends on them |
| Seafile 7.x – 12.x                     | Not tested                     | Not exercised in CI. Updating an existing ref needs `head_commit_id` in the library's information and `update-api?head=`, measured on 13.0.29 only |
| SHA-256 repositories                   | Supported                      | Object format negotiated on the wire (§4.1)                                                                  |
| Encrypted libraries                    | **Refused**                    | `get_repo_id` reads the listing's `encrypted` flag and fails with a clear message (no password path exists)  |
| Single-upload size ceiling             | **Measured: ≈ 2 GiB**          | One CE 13.0.28 deployment accepted 1.75 GiB and reset a 2 GiB upload mid-transfer (`git-remote-seafile doctor <url> --upload-limit` measures this for another deployment, or for a proxy in front of one); the helper therefore caps every pack it writes (`seafile.gcmaxpackmib`, default 1 GiB) and uploads any file of 1 GiB or more in `Content-Range` chunks, which the same server assembled correctly up to the 5 GiB tried |
| Directory listings                     | **Measured: unpaged**          | `GET /api2/repos/<id>/dir/` returned all 1,200 files of a directory on CE 13.0.28 (2026-10-28; first 130, later 1,200) and all 5,100 on CE and on Pro 13.0.29 (2026-11-10, `LargeListingTests`, one request each), and `page=2` or `per_page` are silently ignored: the same complete array comes back, so there is no page to ask for. The helper sends no paging parameter and treats the array as the whole directory; `test_a_listing_of_more_than_a_thousand_entries_is_complete_and_unpaged` pins both facts on a real server (the container workflow runs it). A server that truncated a listing would make a fetch advertise fewer refs, and `gc` mirror fewer; that is not defended against beyond the empty-listing refusal, and no limit above 1,200 entries is known |
| Server-side file locking               | Not used                       | Pro-only, and the owner is the Seafile *user* rather than the machine — see §7                               |
| `seaf-gc` (server storage reclamation) | Administrator's responsibility | Removing a pack from the repository does not free blocks until the server GC runs after the retention window |

Self-hosted instances on private CAs are the common case and are supported through the standard TLS environment variables; see [SECURITY.md](SECURITY.md) and [USER_GUIDE.md](USER_GUIDE.md) §6.

### 4.4 Locking

A cooperative, ticket-based distributed lock at `/.git-lock.d/<nonce>.json`. It is **advisory** (§3.3) and its purpose is to reduce contention, not to provide exclusion.

**The ticket.** Each client deposits one file containing an owner hash, machine identifier, a per-install identifier, holding PID, nonce, expiry, an ordering stamp (`order_ts`), and a grant marker (`holding`). Only its creator writes it, and the nonce names the file. The install identifier is one random token per home directory (`~/.git-remote-seafile/install-id`, created on first use): hostname and the machine identifier (the MAC) are both shared by containers on one bridge — which can also be given the same hostname — so the install token is what tells two such containers apart. **Two containers that mount one home directory share all three identities and have separate PID namespaces**: one's live holder reads as a dead process to the other, which reclaims the lock at once, so give each container its own home (`install-id` is per home; review 9fe723f, fable-A5). A ticket without one (written before the field existed) is judged on hostname and machine identifier alone.

**Acquisition.** A client uploads its ticket, waits one settlement window (one second, or as long as its own ticket upload took if that was longer, at most ten seconds), and re-scans — so a peer still uploading during the first read cannot be overlooked and two clients cannot both conclude they are first. The cost is one fixed interval per push, which the user guide states rather than rounds away.

**Ordering — the grant is the primary key.** A ticket the queue has granted the lock (`"holding": true`) outranks every ticket that has merely asked for it, whatever their timestamps say. Among peers at the same rank, the key is `order_ts`, captured once at acquisition and preserved across renewals, with the directory `mtime` and the nonce as tie-breakers.

The grant has to be primary because `order_ts` is a *client-side estimate* of server time — the local clock plus the offset implied by the `Date:` header, whose resolution is one second, smoothed by a median over recent samples. Approximate shared time is exactly what an expiry check needs and exactly what an ownership decision cannot use: two estimates half a second apart are indistinguishable from a genuinely earlier arrival, so ranking on it lets a newcomer whose estimate happens to land behind an active holder's sort *ahead* of it and acquire the lock mid-push — with its own ticket intact and unexpired, so nothing a ticket read could detect.


The marker must be written in a **second pass**, after the queue has agreed the client won. A marker written on the first upload would claim the lock before it was awarded, and `holding` must always mean "granted", never "asked".

**Expiry and liveness.** A lease is 60 seconds by default (`seafile.locklease`) and is refreshed in transfer every 20 seconds during active socket writes, with no background daemon threads. Reading the remote's refs under the lock renews too (before every directory listing and between batches of 64 reads, never beside a read): it costs ~33 ms a ref on a real server, so a repository with a few thousand tags outlasted a 60-second lease that nothing renewed. Local compute phases (pack generation, `git repack`) renew from *inside* the phase: the bounded subprocess wait runs in slices and the holder renews between them, so a pack build longer than the lease no longer forfeits it to the next client. A renewal failure during compute is not fatal — the fence at the next destructive step decides — but a lease proven lost (`LEASE_LOST`/`LEASE_PREEMPTED`) during an upload aborts the transfer instead of streaming a doomed push to its end. An unexpired lock held on the same machine — verified by hostname, machine identifier and, in tickets that carry one, the per-install identifier, so containers sharing a bridge MAC and a hostname cannot reap each other's live locks — is reclaimed immediately if the holding process has terminated (`OpenProcess` on Windows, `os.kill` on POSIX). The same three-way check gates `unlock` without `--force`: a ticket naming a different install id cannot be judged stale from this PID namespace, so the plain unlock refuses and names `--force`.

**The fence** (`verify_ownership()`). Ownership re-verification is two-part, and both parts are needed:

1. **Lease.** Renewal reads the holder's ticket back before rewriting it. A ticket that is gone (not listed, or answered 404 with nothing contradicting it) or carries a foreign nonce means the lease lapsed and was reaped — most plausibly by a new holder — and renewal fails closed rather than resurrecting it. A ticket that is there but does not parse is `LEASE_UNKNOWN`, not lost: it proves neither.
2. **Queue.** Reading our own ticket back proves the lease and says nothing about whether another client has since been *granted* the lock: in the preemption above, our ticket reads back perfectly while the queue has already given the lock away. The fence therefore also scans the queue and fails when an active ticket sorts ahead of ours.

Three distinct states are reported, because they send an operator to different places:

| State             | Meaning                                             | Message                                                                    |
| ----------------- | --------------------------------------------------- | -------------------------------------------------------------------------- |
| `LEASE_LOST`      | Our ticket is gone or carries a foreign nonce       | `another client took over the lock`                                        |
| `LEASE_PREEMPTED` | Our ticket is alive, but another ticket was granted | `another client was granted the lock while this ticket was still held`     |
| `LEASE_UNKNOWN`   | The ticket could not be read or rewritten, or its folder lists it but the file host will not serve it | `the lock ticket could not be read or rewritten, so ownership is unproven` |

The queue scan is read-only — a verification step that reaped tickets would be doing acquisition's job — and rate-limited to one listing per second, so fencing once per deleted ref does not list the queue once per ref. The lease is still re-proven on every call, so a ticket that has been *reaped* is caught immediately rather than once per window. A ticket that exists and is non-empty but does not parse is a read failure, not an absent holder -- a truncated body would otherwise read a live holder out of the queue -- so the verification scans fail closed on it (`LEASE_UNKNOWN` / "could not inspect"), and so they do on an empty body and on a ticket that cannot be downloaded while a fresh listing still shows it (`is listed but could not be read`); acquisition stays lenient, because a planted unreadable file must not block the lock for ever, and the holder discovers the damage itself at its next renewal. Listing errors are retried and fail closed.

**The one-second reuse is a cost window, not a correctness one** (`_FENCE_REUSE_SECONDS` in `lock.py`). A preemption that *begins* inside the second is seen by the next scan, not this one, so for up to a second the queue half of the fence can still say "no preemptor" after another client was granted the lock. The ticket half is not cached: every call reads and rewrites our own ticket, so a lease that was reaped is caught at once. What the loops that fence many times a second delete is safe for the other client either way: `gc` and the tail merge remove only obsolete packs whose consolidated replacement is already proven present (§4.5), so a peer that was reading one fails its own download and retries rather than losing data; a ref deletion is a request the user made, re-read before it and fenced again after it. The fence that follows a ref write or a ref delete (the one that decides `ok`) reads the queue afresh (`verify_ownership(fresh=True)`, review dfd2269, gemini B1); only the loops that fence many times a second reuse the scan. A fresh scan per step would cost one queue listing per deleted pack or ref, which on a large compaction is hundreds of listings. Reported as a defect in the 4f1cdd4 round and not accepted as one; the window is recorded here instead.

**Fairness below the clock's resolution.** A tie on every key is total and deterministic, so all contenders agree on a winner and mutual exclusion holds; only FIFO *fairness* degrades. This is visible on Windows, where `time.time()` is backed by `GetSystemTimeAsFileTime` with 15.625 ms granularity through Python 3.12 (3.13 moved to `GetSystemTimePreciseAsFileTime`).

**Mixed-version fleets.** The grant marker takes effect once every client pushing to a repository is on v0.8.4 or later. A newer client will not preempt an older holder, but an older client ignores the marker and can still preempt a newer holder. The guarantee is a fleet property, not a per-client one.

**Conflict copies of a ticket.** Simultaneous writers of one ticket path leave `<nonce> (SFConflict ...).json` beside it (measured). The scan reads a copy as a ticket, which is right while its holder is alive (the path may hold the older value and the copy the newer `holding` one), so no other client deletes one. The holder deletes its own at release: the ones a scan saw, and, when it saw any, one more listing for those made since (a push that saw none lists nothing extra). A copy left by a holder that died, or made after that listing, ends with its lease like any ticket.

**Waiting.** A waiter gives up `seafile.locktimeout` after the last sign of progress: the holder changed, this ticket moved up, or the holder's ticket carries a new timestamp (a push renews it as it uploads, so one large push is not a stuck queue). Nothing waits past the larger of 10 x that and 120 s. The automatic tail merge after a push waits at most 15 s. A ticket's body is downloaded once per file id (the id a listing gives is a hash of the content), so a look at a queue costs one listing plus what changed; a remembered body that would get its ticket reaped is downloaded again.

**What the lock does not give.** Every listing and file read asks afresh (a one-off query parameter and `Cache-Control: no-cache`), which defeats a cache that keys on the URL and nothing else. The server sets no deadline for a request already sent (an upload fed for 62 minutes was accepted), an upload or rename reply does not prove which of two simultaneous writers got a name, and there is no conditional delete. So the lock keeps writers apart in ordinary conditions and guarantees nothing (LIMITATIONS.md).

**Management.** Lock status is inspectable read-only via `lock-status`, which never reaps or mutates tickets, and a lock can be released or broken via `unlock` (with `--force` for emergency recovery). `unlock --force` first watches the queue for the longest lease still in force (at most 10 minutes; none when every ticket is expired or its local process is gone) and deletes nothing if a ticket's body changes or a ticket appears, since a running or queued push rewrites its ticket; then it deletes only tickets it watched. A push stalled for a whole lease rewrites nothing and is not detected. A push also warns when the library keeps no history, which only the owner can read. `lock-status` reports whether the winning ticket carries a grant marker; its absence is not an error, but it does mean the marker-based protection is not in force for that lock.

**Version note.** The v0.1–v0.3 single-file lock (`.git-lock.json`) was removed in v0.7.0; the ticket queue is the only protocol, and a leftover mirror is ignored, never read and never deleted. Do not mix a v0.7.0+ helper with a v0.1–v0.3 helper on one repository: those clients predate the ticket protocol and cannot see its locks.

### 4.5 Compaction 

Pushes accumulate packfiles in `/objects/pack/` — one per push, each already delta-compressed against existing remote content at send time. Consolidation therefore buys little in bytes; its job is **packfile-count hygiene**. Every tier follows the same principle: *freeze what is big or old, consolidate only what is small or new*; cost scales with the movable set, never the whole store; and a full rewrite of the history exists as a rare manual reset.

**Who may compact.** A full `gc` removes no object (`-k`); it still mirrors the refs, and on Seafile Professional a folder permission can hide refs from an account that is not the library's owner (an *invisible* folder is left out of its listing of the parent; measured on Pro 13.0.29, ROADMAP B2). So on Pro a full `gc` by such an account refuses before taking the lock (`SeafileClient.hidden_history_risk`, from `/api2/server-info/`, `/api2/account/info/` and the library's `owner`, which is `self` for the owner; an answer the server does not give is a refusal, not a pass), unless `--allow-non-owner` says no rule applies; `--payload-delete` follows the same rule. The tail merge repacks whole packs and prunes nothing, so it does not ask.

**Tiers:**

- **Automatic tail merge (post-push).** The *movable* set is every remote pack below half of `seafile.gcmaxpackmib` (512 MiB by default); larger packs are frozen where they stand — size alone decides, so no state records what was last touched. When the movable-pack count reaches `seafile.gcthreshold` the helper takes the movable packs whose total fits a download budget (2 × `seafile.gcmaxpackmib`, 2 GiB by default — about a minute and a half of lock hold at the measured 0.05 s/MiB) — all of them, or, when the movable total is over the budget, the smallest ones that fit (never fewer than two; a set whose two smallest already exceed it defers to a manual `gc`) — downloads only those packs, enumerates every object in them from their indexes, and feeds that SHA list straight into `git pack-objects`: a pure bag union with **no reachability semantics**, which is what makes it safe — objects whose branches were deleted cannot be filtered out. The merged pack (self-contained; delta bases living in frozen packs are duplicated rather than referenced away) is verified on the remote at its local size, and only then are the originals removed. The budget is also capped by the link: when the push that triggered the run uploaded at least 8 MiB, the run takes no more than that measured rate moves in 150 seconds each way (download and re-upload), so on a 1 MiB/s link the budget is 150 MiB, not 2 GiB (a push that moved less says nothing about throughput and leaves the static cap). The 0.05 s/MiB figure is one server on a fast link; many *small* packs are bound by per-request latency instead (a merge of twenty 2 MiB packs held the lock for 121 s on the review round's real server), which the 20-pack threshold bounds. File count stays bounded at *frozen packs + a small constant* -- but the frozen count itself is not bounded: every push that carried a pack above half the cap adds one that only a manual `gc` merges. (Until this was fixed a movable total above the budget also deferred the merge on every push and grew the count the same way, reproduced on a real server; the smallest packs that fit are merged now.) cost per cycle is 2×tail bytes, not 2×store.
- **Manual full compaction (`gc` subcommand).** Downloads everything, mirrors refs into a scratch bare repository initialised with the remote's object format, runs `git repack -a -d -k -l`, which keeps unreachable objects, uploads the consolidated pack under a name of this run, and removes the obsolete packs. No size cap by design — it is an off-hours decision. It is also the only tier that re-deltas across the entire history, which matters if a payload ever becomes delta-friendly.
- **Mechanics of the tail merge.** The merged packfile is produced with `git pack-objects` fed the plain object-id list read from the movable indexes (`cat-file --batch-all-objects` over the scratch store): no refs are mirrored and no reachability is computed, so an object's fate never depends on what points at it. Deltas are recomputed within the merged set alone; a delta base that lives in a frozen pack is duplicated into the merged pack rather than referenced away, which is why the originals may be removed afterwards. The push-side decision (which packs count as movable) is made from the same listing `tail_merge` re-reads under its own lock, so what triggers it and what it merges cannot drift apart.

The following invariants apply to every tier. **Deletion is gated three times over:**

1. **Ownership** is re-validated before any deletion begins.
2. **The upload is proven, not assumed.** The remote pack directory is listed again and every new `.pack`/`.idx` must appear at the size it has locally, and, for `gc` and the tail merge, each is then **downloaded once and compared by SHA-256** with what was uploaded (the listing carries no hash, and a same-length substitution passes a size check: reproduced in the 0.9.2 review round). The read-back costs one more transfer of the new pack under the lock already held, about 0.015 s per MiB at the measured 64 MiB/s. A push's own pack is still checked by size only, and that is a decision (ROADMAP T3), not an omission: a second transfer of every pushed pack would double the push's cost, the pusher's own repository still holds every object it pushed, the ref is written only after the size proof, and a damaged pack is found by the next fetch's index-pack, which fails loudly instead of losing anything the pusher still has. A truncated write, a proxy that answered `2xx` for a failed upload, and an `.idx` that never landed all look identical to a successful upload otherwise. An unverifiable upload is a **refusal, not a warning** — until the new packfiles are proven present, the old ones are the repository's only complete copy.
3. **Ownership** is re-validated again before each individual pack is removed.

Order matters between gates 1 and 2: the ownership check runs first so that a lost lease is reported *as* a lost lease rather than as "the bytes are not there".

Losing the lease part-way through cleanup stops the remaining deletions and says so, rather than failing the run: the consolidated packfiles are verified by that point, so the leftovers are only clutter. The result distinguishes "deleted nothing" from "deleted some, stopped", and reports `status: "incomplete"` — never `"ok"` — when it stopped short, exiting non-zero. The operation also exits non-zero on a failed compaction.

Related details:

- **The ref mirror is one `packed-refs` file, read back by git.** A ref name is a path on the remote but not a safe local one (`Feature`/`feature` are one file on Windows and macOS, `NUL` is a device, `x./y` loses its dot), so a loose file per ref silently mirrored fewer refs than the remote had, and `repack -a -d` pruned the loser's commits. A single file has no filesystem to collide on, and `git for-each-ref` must return exactly the refs that were written before anything is repacked. The walk is strict: a ref that cannot be read, or a directory its parent listed that then answers 404, is an error that deletes nothing (a 404 is indistinguishable from "empty" to `list_dir`, which is right for a namespace nobody created and wrong here).
- **Remote packs are verified before compaction runs**: a pack that fails to download, or whose size disagrees with the directory listing, aborts the operation.
- **New packs publish `.idx` before `.pack`** -- both on a push and in compaction. Every reader keys on `.pack` names, so an interrupted publish leaves an inert orphan index rather than a pack whose pair never landed; and when an upload cannot be verified, the push removes what it posted before any ref names it.
- **The long captured phases say they are alive**: the repack and the tail's `pack-objects` run with output captured, and a throttled `progress: <phase> ... Ns` line is emitted between the sliced waits that renew the lease.
- **Downloaded `.idx` files are validated with `git verify-pack`** (without `-v`: the flag prints one line per object and the captured output reached ~0.6 GiB for a 10M-object pack; the exit code is the verification); a corrupted or truncated index is discarded and reconstructed locally with `git index-pack`.
- **The scratch repository is initialised with the *remote's* object format**, and `verify-pack`/`index-pack` are run with `-C <bare-repo>` so they inherit it. Both halves are required, because those commands run with `GIT_DIR` scrubbed and either alone still fails on a SHA-256 remote.
- **Scratch space comes from the system temporary directory** (`TMPDIR`, or `TEMP`/`TMP` on Windows) and needs room for about twice the packs it downloads plus a 64 MiB margin, and the tail merge for a third copy of its largest new pack, which its read-back downloads beside the others (`scratch_needed()` in `gc.py` computes it). `gc`, `gc --tail` and `repair` check that before the first download, once the pack list is known under the lock, and refuse naming what they need; `--allow-low-disk` starts anyway, and the automatic tail merge after a push skips instead. A free space that cannot be read does not block.
- **`git repack` is not a lock primitive.** Ownership is proven by the fence (§4.4), not by the presence of a Git lock file.
- **Removing a pack from the repository does not reclaim server storage.** Raw reclamation requires the administrator to run `seaf-gc` after the library retention window has elapsed.

**Repair (`git-remote-seafile repair`, `repair.py`).** A ref whose tip no remote packfile carries — a pack removed out of band, or lost to an interrupted publish — is what the RUNBOOK's manual delete-and-repush fixes by rewriting the ref. The automated repair reads the remote's packs into a scratch repository (the same verified download and index as a compaction, §4.5), enumerates every object they carry with `cat-file --batch-all-objects`, and diffs every ref tip against that set; a tip that is there has its history walked too (`rev-list --objects`), since a lost base pack leaves the tip's own pack and clones fail on the ancestors (review 06cc623). For each broken ref it builds one pack in the *local* clone — `rev-list --objects` of the tip minus the covered set, so a ref whose objects arrived with another ref's repair pays once — and uploads it, proven by the fresh listing's sizes and then by a read-back SHA-256, the same two proofs deletion is gated on. It never deletes and never writes a ref, so its worst case is a duplicate pack a later gc collects, and the local clone without the objects is reported per ref rather than skipped. The lock is held throughout: the coverage answer must not be invalidated by a concurrent compaction reshaping the pack set it came from.

### 4.6 Git LFS

- Implements the official Git LFS line-based JSON custom transfer protocol, handling `init`, `upload`, and `download` events over standard I/O.
- Large binary assets are stored directly in Seafile `/lfs/` while commit histories stay small.
- Progress events carry incremental `bytesSinceLast` rather than total file size, so throughput rates and ETAs are accurate.
- Transfer scratch storage is placed under `.git/lfs/tmp` when available, eliminating cross-volume copies.
- **An upload is proven before git-lfs is told it is complete.** After the upload the object's directory is listed and the object must be there at its size; otherwise the event fails (`the server accepted the upload but lists ...`) and git-lfs retries or reports it. A 2xx alone is not proof: a proxy can acknowledge a failed upload, and git-lfs then records the object as pushed, so `git lfs prune` could remove the only copy. An object is uploaded as `<oid>.part-<token>` and renamed onto its oid, so two machines uploading one object leave no `(SFConflict ...)` copy; the folder is listed once after the rename: a `<oid> (1)` copy beside an object of the right size is removed, a wrong-size object under the oid is replaced by it, and a failed publish removes its part file (a push killed mid-way can leave one, harmless).
- A JSON line that is not an object is skipped with a warning, as a malformed line is; neither stops the agent.

A dual-remote configuration (GitHub plus Seafile) is a supported topology, but note the interaction: with `lfs.standalonetransferagent seafile` set, LFS objects route to Seafile **even when the Git remote being pushed is not Seafile**. See [USER_GUIDE.md](USER_GUIDE.md) §11.

### 4.7 Pre-flight Safety Guardrails (`safety.py`)

Before any push, the helper runs pre-flight checks to prevent data loss and filesystem thrashing:

1. **Zero-Configuration Client Discovery**: Reads the local Seafile desktop client's SQLite configuration (`repo.db`, discovered via `<ccnet>/seafile.ini`) to map all actively synced local libraries and their root directories (`discover_local_synced_libraries()`). A folder name is matched to the remote only when the library's repo id is otherwise unknown, so two local libraries that happen to share a folder name are not conflated.
2. **Trap 1 (Working Tree & Remote Collision)**: Detects if the current Git working tree resides inside a synced library and shares the exact path with the remote URL. Hard-aborts before locking or uploading, so server packfiles cannot download over an active working tree. During `git clone` no work tree can be named yet, so the guard resolves the *clone destination* from the `GIT_DIR`/`GIT_WORK_TREE` variables Git exports to the helper (measured: `GIT_DIR` is the destination's `.git`, absolute) before falling back to the process cwd — so cloning into a synced library is blocked regardless of where the clone was launched from.
3. **Trap 2 (Download Reflection Loop)**: Detects pushes into synced libraries where the remote subfolder is not listed in `seafile-ignore.txt`. Aborts to prevent the desktop client from downloading server packfiles back to the local drive. The helper's parser is deliberately more permissive than the client's: it is a safety net, not a reimplementation of the client's glob rules. The direction matters: a pattern the guard reads as covering the folder but the client would not honour (case-folded matches, a wildcard crossing `/`) lets the push proceed, and the client then downloads the packs back; the guard never blocks a push the client would have ignored.
4. **Library Typo Suggestions**: Uses fuzzy matching (`difflib.get_close_matches`) against `/api2/repos/` to suggest the intended library when a name is misspelled. Suggestions are built from the listing the lookup already fetched.
5. **Git Protocol Conformance**: Emits standard `error <dst> safety check failed: ...` lines on `stdout` and full human-readable diagnostic guidance on `stderr`.
6. **Bypass Controls**: Supports non-interactive CI environments via `SEAFILE_SKIP_SAFETY_CHECKS=1` or `git config seafile.skipsafetychecks true`. That key is read through the system/global-scoped reader, so a repository-local value cannot disable the guard.

The Seafile ignore file is **`seafile-ignore.txt`** — no leading dot — and it is read from the **library root only**. Its patterns are root-anchored and use glib globs, where `*` crosses `/` and a trailing `/` matches a folder and everything beneath it. It is **not retroactive**: a file already synced is not removed by adding a pattern.

### 4.8 Configuration

All behavioural settings resolve through one `RemoteConfig.load()` passed to both the push lock and compaction, so the two cannot disagree:

| Key                        | Default | Meaning                                                           |
| -------------------------- | ------- | ----------------------------------------------------------------- |
| `seafile.locktimeout`      | `60`    | Seconds to wait for the lock *since the queue last moved or its holder last renewed* before giving up (capped at the larger of 10 x this and 120 s; USER_GUIDE §6) |
| `seafile.locklease`        | `60`    | Lease duration in seconds                                         |
| `seafile.autogc`           | `true`  | Tail-merge the small packs automatically after a push once their threshold is exceeded (set `false` to only be told) |
| `seafile.gcthreshold`      | `20`    | Movable-pack count at which auto-GC triggers (§4.5) |
| `seafile.gcmaxpackmib`     | `1024`  | Largest pack written (`remote.<name>.seafilegcmaxpackmib` overrides it for one remote), in MiB (`--max-pack-size` for pushes, tail merges and full gc); packs at or above half of it are never moved by tail merge; the automatic download budget is 2 × this, above which auto-GC defers to a manual run (§4.5) |
| `seafile.forcefilehost`    | `false` | Force the file-host header on uploads                             |
| `seafile.skipsafetychecks` | `false` | Disable pre-flight checks (system/global scope only)              |
| `seafile.gittimeout`       | `300`   | Seconds one git subprocess may run (system/global scope or environment only) |


Implausible values — a negative timeout, a non-positive lease, a sub-1 threshold, a non-positive git ceiling — fall back to the documented defaults **with a warning**, rather than defeating the mechanism silently.

**Scopes.** The tuning keys read every git config scope, a repository's own `.git/config` included, and that is deliberate: their reach is the checkout that set them. The lease a contender honours is the one recorded in the *holder's ticket* (§4.4), so `seafile.locklease 1` in a repository's config shortens only that checkout's own protection — the ticket has declared its own lock abandonable after a second, any takeover still fails loudly at the fence (§3.3), and the cost is that checkout's liveness, never another machine's safety. An inflated lease whose holder then crashed is what `lock-status` and `unlock --force` exist for (§4.4). `seafile.locktimeout` and `seafile.gcmaxpackmib` are local in the same way: one governs how long that checkout waits, and the other cannot lose content — an over-cap upload fails loudly and pushes and merges add packs only, while any deletion a merge performs is still gated on proving its replacement (§4.5). A one-second lease is therefore a self-inflicted slow injury, not a defeated mechanism. The two restricted keys are different in kind, because each protects something the repository itself must not control: `seafile.gittimeout` bounds a wedged git child that would hold the lease open past expiry for *every* client (§3.3), and `seafile.skipsafetychecks` disarms the pre-flight guardrails (§4.7).

### 4.9 Module Map

| Module                               | Responsibility                                                                                                                                                        |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `url.py`                             | Seafile URL parsing, scheme extraction, port normalization, path validation (`parse_seafile_url`, `SeafileURL`)                                                       |
| `config.py`                          | Git configuration resolution with typed structured defaults (`RemoteConfig`)                                                                                          |
| `client.py`                          | Seafile Web API client, token discovery, server-time estimation                                                                                                       |
| `refs.py`                            | Ref namespace advertisement, concurrent ref enumeration, mirror ref handling                                                                                          |
| `packs.py`                           | Remote packfile discovery, streaming download, integrity verification, atomic installation (`fetch_and_install_pack`, `check_remote_has_packs`, `is_valid_pack_name`) |
| `lock.py`                            | Distributed ticket-based lease (`RemoteLock`), ownership fencing                                                                                                      |
| `gc.py`                              | Remote packfile compaction — full `gc` and the automatic tail merge (§4.5) — and verified deletion                                                                                                                      |
| `repair.py`                          | Restore refs whose objects no remote packfile carries (§4.5 Repair): enumerate, diff tips, upload from the local clone; never deletes, never writes a ref                                                              |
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

A commit carries only what `.gitignore` permits, so the snapshot tool (`git seafile-snapshot`, `git_remote_seafile/snapshot_tool.py`) captures what a commit structurally cannot: the whole tree, including ignored files, into a separate **vault** repository whose `--work-tree` is the source. It is deliberately not a subcommand — it does not extend the protocol and imports nothing from `git_remote_seafile` unconditionally.

Its invariants are stated in §3.4; the full design — the vault, byte-exactness enforcement, restore verification, the cost model, and the options it refuses — is in [SNAPSHOT.md](SNAPSHOT.md), which is the authoritative write-up. Since 0.9.1 a nested repository is captured as its files (not its `.git`), since 0.9.2 the modification times of git-stored files travel in `.seafile-payload/mtimes.json`, and large immutable files are stored by hash outside git (payload mode, [PAYLOAD.md](PAYLOAD.md)). A directory the tool cannot read stops the run rather than leaving a hole: `git add` only warns about one.

The vault's object store is maintained on the same tiered principle as §4.5, but locally Git performs the mechanics natively:

- **Report only (`--maintain`)**: loose vs packed bytes, free space, whether a repack would fit. No changes.
- **Automatic incremental**: after each snapshot commit (before push), best-effort — it may fail without failing the snapshot — `git repack -d` + `git prune` packs only the loose tier once accumulated loose data passes ~256 MiB (an object-count trigger is git's own `gc --auto`, which the tool's `git fetch` launches); existing packs are untouched but serve as delta bases. Unreachable objects stay loose, so prune can still delete them: dead space is never sealed into a pack. Frequency self-regulates (a small-delta repo repacks rarely), and the free-space check scales with the loose size, not the store.
- **Manual full (`--full-repack`)**: `git repack -ad` + prune → one consolidated pack. Only after large deletions or ref rewrites (to reclaim space) or when local pack count has grown high.

Object *storage* is a per-repository write-time policy, orthogonal to both tiers. Two costs scale with raw bytes and buy nothing on data that neither compresses nor deltifies: deflate during staging, and the delta search in `pack-objects` (the helper's push, and the vault's own `gc --auto`) over every blob below `core.bigFileThreshold`. The tool therefore samples the tree once before the first staging and, for a large incompressible payload, sets `core.compression=0` and `core.bigFileThreshold=50m` in the vault's own config (the *raw profile*; `snapshot.profile` remembers the decision, a vault that grew past 2 GiB is sampled again per doubling, before that run stages). Both settings are encoding/packing strategy, never content, so they can be flipped at any time.

---

## 5. Failure Model

Every failure the helper can detect maps to exactly one of three responses. The distinction is deliberate: treating a warning as a failure reports good work as broken, and treating a failure as a warning is how data is lost.

| Response                                   | When                                                               | Examples                                                                                                                                                                                            |
| ------------------------------------------ | ------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Fail closed** (abort, non-zero)          | The safe state cannot be proven                                    | Remote pack failed to download or verify; a listing error during ref discovery; a state file that is listed but cannot be read; the server's edition cannot be read when it decides who may compact; the consolidated upload could not be verified; the lock cannot be acquired within the timeout; a safety check trips |
| **Fail loud** (report as a protocol error) | A race was lost or a write contradicted                            | Ref read-back mismatch → `error <dst> fetch first`; fast-forward violation → `error <dst> non-fast-forward`; ownership fence fails → the state-specific message from §4.4                           |
| **Warn and continue**                      | The operation succeeded, but a check could not settle the question | Ref read-back returned `None` or hit a transport error → unverified write; unknown directory-entry types and malformed LFS JSON lines; implausible config value → documented default used           |

Specific mappings worth stating:

- **Deleting a ref that does not exist** is reported as git's own `remote ref does not exist`, as it is for any remote, and `--dry-run` says the same. The ref is read first so that the target is proven to be a file (a delete of `refs/heads/` would otherwise take every branch) and so the lease can be fenced before the deletion.
- **Errors propagate as exceptions, never as process exits.** The library raises a typed error — `SeafileClientNotFoundError` and friends — and `cli.py` is the only layer that turns one into an exit code and a message. A library that called `sys.exit` directly would terminate before the message was chosen, which is how a subcommand ends up reporting `UnboundLocalError` instead of the failure that actually happened.
- **A push destination that would delete a directory** is refused; only file refs are deletable. A bare `push :refs/heads/` is refused rather than deleting every branch.
- **Losing the lock during gc cleanup** stops the remaining deletions and reports them; it does not fail the run, because the new packfiles are already verified — but it reports `status: "incomplete"` and exits non-zero, so a scheduled job can tell it from a compaction that finished.
- **A ref that cannot be read is never dropped silently.** Fetch and `ls-remote` name it on stderr and do not advertise it (so one planted file cannot make a repository unfetchable); a refs directory that its parent listed and that then answers 404 is retried once and then an error, because advertising the rest as the whole repository is how a fetch quietly loses branches. `gc` and any caller that decides what to *delete* from a fetch sets `SEAFILE_STRICT_REFS=1`, which turns every unreadable ref into an error.
- **A landed push is never reported rejected.** Failures after the ref was written and verified (the default-HEAD bootstrap) are warnings that name `set-head`.
- **A remote named like a subcommand** (`gc`, `test`, `unlock`) is routed to the helper when git is driving it: `GIT_DIR` set, stdin not a terminal, and the protocol's first word waiting on it. A person at a terminal, or a hook, still gets the subcommand.
- **A pack the server refuses is split, not resent as it was.** An upload that fails with HTTP 413, or on the connection for a body of 8 MiB or more, removes the files that attempt uploaded (pack names are content hashes, so the retry's differ), halves the pack cap and rebuilds, at most six times and never below 4 MiB. The lease is renewed throughout and a lost lease aborts as before. After a 413 four fifths of the cap that worked is written to the repository's `seafile.gcmaxpackmib` (a real nginx limited to 48 MiB took 32 MiB packs and refuses near 45, so the cap itself is not safe to keep); a bare reset is retried but not remembered, since it may have been the network. The cap is kept per remote (`remote.<name>.seafilegcmaxpackmib`, read before `seafile.gcmaxpackmib`): a refusal is one server's proxy, and the repository-wide key would also lower another remote's cap and its tail merge's frozen-pack line; a push by URL has no remote name and keeps nothing. Exhausted, the push fails with the server's own error and no ref was written (`helper._upload_push_pack`; `tests/test_e2e_pack_split.py` drives it through git).
- **An error a second try cannot change is not retried.** A library that does not exist, a token refused while listing libraries and an encrypted library are `SeafilePermanentError`; the ref listing's single retry (for a directory that vanished between two requests) skips them.
- **A connection that dies is a `SeafileAPIError`, whenever it dies.** `SeafileConnectionError` is raised for a request that fails and for a streamed body cut short (a reset, a chunked body that ends early), so the handlers written for `SeafileAPIError` (the listing's single retry, the cleanups, the pack download) see both; it is also a `requests.RequestException`. Its text names the method and the path or the link's origin, never the query or a token.
- **A failed ref write removes the empty folders it made**, deepest first and only while they list empty, skipping one the server does not have (a listing answers `[]` for a folder that was never made) and only while the push still holds its lease. A leftover empty folder under `refs/heads` stops every later fetch, which is why it is removed; any failure, including a listing the account may not see on Pro, ends the cleanup and leaves the folder.
- **A library at its quota cannot be cleaned up with this tool.** Every operation that frees space first uploads a file (the lock ticket; `gc`'s and `--payload-delete`'s state files), and a full library is expected to refuse uploads, so free space in the web UI first. What a full library answers to the ticket upload is **unmeasured** (review 9fe723f, fable-A2); the message is whatever the server says.
- **A failed auto-GC after a push** does not fail the push. The push succeeded; compaction is housekeeping.
- **A stale cached library id is not detected** (`SeafileClient.get_repo_id`). A cache hit is served without a request, so a library deleted server-side since the last lookup fails later, at the point of use, with the server's error rather than a clean not-found. This is a known limitation (§7), not an oversight: the revalidation that existed briefly cost a listing fetch on every lookup.
- **A malformed port is an invalid URL, on every path.** `parse_seafile_url` and `normalize_netloc()` both report `invalid port '<value>'` and name the URL, rather than letting urllib's bare `ValueError` escape — that message mentions neither the URL nor the fact that the fault is a *URL* fault, which sends the reader looking at the server. The guarded read is on the credential, transfer-session and URL-adjustment paths.
- **An empty remote is not necessarily a new one.** A listing with no ref is checked against the object store: packfiles with no listable ref is an error, not an empty repository. And when there is nothing at all -- no `HEAD`, no ref, no pack -- but the clone the helper serves holds refs that remote's fetch stores (read from its fetch refspecs: `refs/remotes/<name>/` for an ordinary clone, every ref for `git clone --mirror`), the path was moved, renamed or deleted in the web UI (Seafile answers 404 for both), so `list` fails naming `git remote set-url` instead of advertising nothing, which made `git fetch --prune` delete every tracking branch -- and, in a mirror, every branch -- and exit 0. Configuration cannot name every shape, because the helper never sees a command-line refspec (a `git clone --bare` stores `refs/heads/*` with none) and `refs/tags/` is never a configured destination, so the helper also remembers what each remote advertised: after every non-empty fetch listing it writes the ref names to `<git-dir>/seafile-advertised/<remote>` (keyed by URL, temp file and rename, silent on failure), and an empty advertisement for a remote whose record is non-empty is refused the same way, naming the file to delete if the repository was removed on purpose (ROADMAP Z27). A first clone tracks nothing, an anonymous `git fetch <url>` has no remote name, a remote re-pointed at another URL is not judged by the old record, and `list for-push` is not checked: pushing is how a deleted repository is made again (ROADMAP B1). Such a push warns, though, naming `git remote set-url`: a folder that was only moved would otherwise be recreated with one branch at its old path, after which this guard never fires again (review 06cc623).
- **An empty remote has no inferable object format.** The format is derived from ref hash lengths, and there are no refs; the first push therefore assumes the local repository's format. A remote whose refs were all deleted is not empty: under the lock the push reads the format from its pack names, and refuses a remote holding packs of both formats (review 06cc623: a SHA-1 push into a SHA-256 remote with no refs left mixed the two).
- **A short download is a failure.** `Content-Length` is compared against the bytes actually written, and a mismatch raises. Returning success because the HTTP layer did is the shape of failure this project treats as the worst kind: a packfile that is quietly incomplete is a corrupt object store, found later and far from the cause.
- **"Cannot tell" is never answered as "does not exist".** `dir_exists()` returns `False` only for an explicit 404 and raises otherwise, which is what `list_dir()` beside it already did for anything that is not 200 or 404. A transient 5xx used to read as an absent directory, and the ref-pruning path acted on that reading; it now stops the loop instead of deleting a parent. `mkdir_p` likewise aborts with the client's own message rather than proceeding to attempt a creation it cannot confirm. The one narrowing of a non-404 answer into "absent" is the Pro rule of §4.3 item 5, and it rests on a 404 from the listing, not on the file read's status. The reverse holds for a push: a ref that reads as absent (its file host answered 404 for that file, or served an empty body) but that the ref directory still lists is not treated as a new branch -- skipping the ancestry check would replace it with unrelated history -- and the update is refused naming `git-remote-seafile test`; so is one whose folder cannot be listed twice running, since "cannot tell" is not "not there". A plain `--force` still overwrites, because that is what it asks for. The same rule holds for every state file whose absence decides something: `HEAD` (a push sets it only when the folder does not list it), a lock ticket `unlock --force` could not delete (gone only when no longer listed), and the payload's `gc-seen.json` and `gc-pending.json` (a listed marker that cannot be read stops the run). They are read through one reader, `read_listed_text`/`read_listed_bytes` in `client.py`, and a test lists every raw read left with the reason its "absent" is safe.
- **A refusal names the permissions.** A 403 on listing, checking or creating a folder, or on an upload link, ends with what it means (`This account may not see here` / `write here`, and that a folder permission applies below it): on a push the message starts with whatever the helper was doing -- usually taking the lock -- which otherwise points the reader at the lock.
- **A server time that was never learned is announced.** `get_server_time()` still falls back to the local clock when no `Date` header has been seen — a server that sends no date must not make the lock unusable — but it now says so once on `stderr`. Silence would have rested the lock's ordering on a clock the protocol does not trust (§3.3).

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
- **The lock queue is not a security boundary.** Tickets are advisory and readable by anyone with access to the library. They disclose the owner hash, the machine identifier, the per-install identifier, the holding PID and the nonce. Do not treat the lock directory as private.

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
| A planted multi-megabyte ref, HEAD or ticket                  | A ref listed over 4 KiB is not read; text files declared over 16 MiB are refused                                                                        |
| A stale lock holder writing inside a live holder's push       | Ownership fencing at every destructive step; the fence detects both takeover and preemption, with distinct messages (§4.4)                              |
| Information disclosure through the lock queue                 | Documented as readable; no secret is placed in a ticket beyond a token-derived hash                                                                     |
| A silently truncated backup                                   | The snapshot tool's excludes are opt-in and named; an omitted file is never silent (but a pipe, socket or device node cannot be stored and is skipped without a note: SNAPSHOT.md section 4, "Exclusions are never silent")                                                                    |

### 6.4 What this design does not protect against

- **A malicious server operator.** They hold the content and can serve anything; validation catches a corrupted pack, not a deliberately crafted history.
- **A compromised account.** The lock is advisory and per-account; a second client using the same credentials is not distinguishable from the first.
- **An attacker with library write access.** They can delete refs and packs, or plant a `.git-lock.d/` queue that changes who wins.
- **Transport downgrade.** The helper does not force HTTPS; a `seafile://` URL without an explicit scheme is resolved by the rules in §4.3, and a plain-HTTP remote is the user's choice. TLS configuration is environmental (see [SECURITY.md](SECURITY.md)).

---

## 7. Non-Goals

Explicitly out of scope, with the reason, so a reader does not infer an intention that is not there. The user-facing consequences of these and of the measured server limits are collected in [USER_GUIDE.md](USER_GUIDE.md) §14, "Known Limitations and What They Mean for You".

- **A true mutex.** Seafile offers no atomic create-if-absent, no conditional delete, and no server-enforced lock on Community Edition. No arrangement of files and clocks provides mutual exclusion on such storage. The lock is advisory and documented as such; ref updates rest on the server's conditional update and a read-back (§3.4), not on it. A content-addressed ref scheme that removes clock dependence from correctness entirely is a possible future direction, but it is a protocol change and has not been designed here.
- **A server-side lock dependency.** Seafile Pro's file-lock API exists, but it is Pro-only, the lock owner is the Seafile *user* rather than the machine — so for the common single-account, several-machines scenario it fences nobody — and it would require a patched server on CE. It may become an optional probed capability; it will not become a requirement.
- **Client-side encryption.** Use `git-remote-gcrypt` in front of this helper if that is the requirement.
- **`--depth` and `--filter`.** Not implemented; a shallow or partial clone is a full one, and a `Note:` says so. The helper never *creates* such a repository, and the fetch-skip guard exists only for a repository that is shallow or partial for another reason (§4.1).
- **`--atomic`.** Not advertised, so Git fails the multi-ref push clearly rather than leaving it half-applied.
- **Signed pushes and `push-option`.** Not implemented.
- **Peeled tags (`^{}`).** Not advertised; an annotated tag appears as its tag-object SHA. Git copes; `ls-remote --tags` output has not been compared against a native remote.
- **Bare vaults.** The snapshot tool's vault is a working repository with a `--work-tree`. `git init --bare` re-shapes `--git-dir`, the tests, the documentation and `restore`; it is a deliberate revisit, not an oversight.
- **Server storage reclamation.** Removing a pack from a repository does not free blocks on the Seafile backend; that is `seaf-gc` and the administrator's retention policy.
- **A repository health command.** A `fsck`-style subcommand that reports stray refs, orphaned tickets and half-uploaded packs would back the manual procedures in [RUNBOOK.md](RUNBOOK.md). Partly implemented: `git-remote-seafile doctor <url>` reports conflict copies anywhere under the repository path (ROADMAP S14); stray non-conflict refs, orphaned tickets and half-uploaded packs are still manual, as the runbook gives them.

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
