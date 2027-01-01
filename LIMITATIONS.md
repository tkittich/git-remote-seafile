# Limitations: read this before relying on this tool

This page is about **v0.13**. A Seafile server stores files and runs no Git: it has no server-side atomic check-and-set, no enforced lock, and no timeout on a slow in-flight upload. This tool does what a client can on top of that, so it **cannot give the guarantees of a Git server**. If you need those, use a Git server.

"Not guaranteed" means a known way to lose data exists; "no known loss" is not a mathematical proof.

## How to keep your work safe (TL;DR)

1. Update every machine to the same version before running `upgrade`.
2. Keep the Seafile library **unsynced** in the desktop client and never edit or delete repository files in the web UI while in use.
3. Connect directly to one Seafile server (no caching proxies).
4. Keep **library history** turned on (7–30 days — it is the only server-side undo).
5. Run `git-remote-seafile doctor <url>` after anything unusual, and `git-remote-seafile gc <url>` when a push suggests it.
6. Keep another full clone somewhere else.

## How it works

Repository state lives in write-once log entries (`log/`), not ref files and a lock. Every change counts only after reading back as the writer's own bytes, so two concurrent pushes cannot overwrite each other (the second is told `fetch first`), and deletes happen only after a grace window following a log entry that no longer references the file. Pre-0.12 clients fail safely on upgraded repositories without changing anything.

## Supported setups

| Setup | Status |
| :--- | :--- |
| One Seafile server (CE or Pro 13.0), reached directly; single or concurrent writers | Supported |
| Other server versions, clusters, or storage backends | Untested |
| Caching proxy in front of API calls or file downloads | **Not supported** |
| Seafile desktop sync enabled on the library holding the remote | **Not supported** |
| Manual edits, deletes, or restores in the Seafile web UI while in use | **Not supported** |
| Pre-0.12 clients on an upgraded repository | Refused safely; if an old client wrote to old paths, the next write stops until `upgrade` takes it in |

## Everyday limits

| Area | What it means for you |
| :--- | :--- |
| Multi-ref push | One log entry writes all refs. Without `--atomic`, one refused ref does not stop the others; with `git push --atomic`, none is written |
| `gc` and space | Pushes never delete or merge. Space is reclaimed only by `git-remote-seafile gc <url>` (replaced packs after 1 day, `upgrade`/`payload gc` retired data after 1 month, unreferenced uploads after 90 log-entry days, killed large uploads after 1 week). `gc --full` archives unreachable commits for 1 month and needs room for a second copy. Secrets pushed once remain in library history until it expires |
| Log growth | Every push, `gc`, `repair`, and `upgrade` adds one small file under `log/` (sharded by 1,000); 0.13 does not prune old entries (~13,000/year for a small team; more for hourly snapshots) |
| After `upgrade` | Old packs and large files stay for 1 month, so the repository counts twice against quota until `gc` removes them |
| After `repair` rebuilt payload index | `gc` will not sweep unnamed payload files older than the rebuild, keeping originals if a missing folder later returns |
| Library restored in web UI | Clones detect the rollback and refuse to push until you run `git-remote-seafile doctor <url> --accept-rollback` |
| Snapshot large files | Files missing from every copy and source are recorded as lost; `restore`, `payload verify`, and `payload gc` report them. Unpushed snapshots older than ~90 log-entry days can have their unnamed uploads swept by `gc` |
| `payload gc --payload-delete` | Unlinks unused objects immediately (restorable via library history for 1 month). Pass `--vault <vault>` so unpushed snapshots count; a deleted branch still pushed by another scheduled vault will reappear |
| Concurrency & scale | A push makes ~100–250 requests; competing pushes to the same branch get `fetch first` |
| Shallow / partial clones | `--depth` and `--filter` are ignored with a note — everything is downloaded |
| Seafile Pro permissions | Do not set per-folder permissions inside a repository. `upgrade` (prompts on group libraries) and `payload gc --payload-delete` should run as the library owner; non-owner `gc` skips folder deletes |
| Library history | Without Seafile library history, any accidental deletion on the server is final |
| Server rate & clocks | ~3,000 requests/min per account (large jobs slow down). Grace windows rely on server timestamps |

## The file store (`sfblob`)

Numbered copies `<sha> (N)` left by concurrent writes are cleaned up safely by `sfblob free` after renaming to a unique `<sha>.dup-...` name and proving the main `<sha>` object by listing or hash. Windows-hostile names (`CON`, `a:b`) are stored and reported when skipped on Windows. Only mtime and the executable bit are preserved (not ACLs, owners, or extended attributes).

**Shared `sfblob` stores (security):**
- `sfblob get .` puts **only your own files** in place; another account's files go under `~/<store>-from-<account>/`.
- `sfblob get NAME` places another account's files in `NAME`, **except** dotfiles, startup/profile/program folders (`AppData`, `Library`, `Start Menu`, `Startup`, `PowerShell`, `bin`, `Desktop`), and top-level home files you didn't name — those go to `~/<store>-from-<account>/`. Files written by another account never get the execute bit.
- `sfblob get` refuses to write a stored `.sfblob` file or folder so another account's archive cannot turn a local directory into a registered root.

## Rare cases & what `repair` does not do

- **UTF-8 mode disabled (`-E`, `-I`, `-X utf8=0`):** non-UTF-8 locales cannot push non-ASCII branch/tag names; `git seafile-snapshot` and `sfblob` refuse to run there unless started via the packaged `bin/` launchers.
- **Same-second, same-size rewrite with restored mtime:** on Linux/macOS Git cannot detect it; a snapshot keeps the old bytes until the file changes again.
- **Memory-mapped writes on Windows** (numpy `memmap`, SQLite, LMDB): mtime/size stay unchanged; pass `--rehash` to re-read bytes.
- **Slow/retried proxies:** may leave an unreferenced pack that `gc` later sweeps.
- **Damaged pack at exact size:** log stores each pack's SHA-256 (`doctor` and `repair` catch it; push checks size only).
- **Damaged LFS/payload object >= 1 GiB:** not repaired in place; delete the damaged file in the Seafile web UI and push again.
- **Deleted branch after `gc --full`:** commits stay in retired packs for 1 month, but no command restores the branch name (restore from library history or push from a clone).
- **What `repair` does and does not do:** `repair` recovers lost packs or refs from retired packs or a local clone on whole evidence only. It does **not** search library trash, damaged log histories, or missing snapshot payload files (use `git seafile-snapshot payload verify` and restore from a clone).
