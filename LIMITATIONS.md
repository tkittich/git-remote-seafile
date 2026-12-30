# Limitations: read this before deciding to use this tool

This page is about **v0.12 (draft, not released)**. A Seafile server stores files and runs no git. It has no "change this only if nothing else changed", no lock it enforces, and no deadline for a request already sent. This tool does what a client can do on top of that. It **cannot give the guarantees of a git server**. If you need those, use a git server.

"Not guaranteed" means a way to lose something is known. "No known loss" is not a proof. The cases and the tests behind each line are in [EDGE_CASES.md](EDGE_CASES.md); the causes are in `ROOT_CLASSES.md` of the specs tree.

## What 0.12 changed

A repository is a log of write-once entries, not ref files and a lock. A change counts only when it reads back as the writer's own bytes, so two machines pushing at the same moment cannot overwrite each other: the second is told `fetch first`. A delete follows an entry that no longer names the file, and waits (a day, a month or longer, below). Most of the "rare cases" of 0.10 (a late write bringing back a deleted branch, a lock that two clients hold) cannot happen in format 2. Older versions cannot use a repository once it is upgraded; they fail and change nothing.

## Supported setups

| Setup | Status |
|---|---|
| One Seafile server (CE or Pro 13.0), reached directly; one person or several, including pushes at the same moment | Supported |
| Another server version, a cluster, another storage backend | Untested |
| A caching proxy in front of the API or file downloads | **Not supported** |
| Seafile desktop sync on the library that holds the remote | **Not supported** |
| Editing, deleting or restoring the repository's files in the web interface while in use | **Not supported** |
| Older versions of this tool on an upgraded repository | They fail and change nothing; an old client that wrote into the old layout after `upgrade` is detected by the next 0.12 write, which stops until `upgrade` takes it in |

## Everyday limits

| What | Limit |
|---|---|
| A push of several refs | One entry writes them all. Without `--atomic` a ref that is refused does not stop the others; with `git push --atomic` none is written |
| `gc` and space | A push deletes nothing and merges nothing. Space comes back only when you run `git-remote-seafile gc <url>`: a replaced pack after a day, what `upgrade` or `payload gc` retired after a month, an upload nobody named once 90 days of log entries have passed, the temporary of a killed large-file upload after a week. `gc --full` also moves commits no branch reaches into a pack that is deleted a month later, and needs room for a second copy. A secret pushed once stays in the library's history until that expires |
| The log is never pruned | Every push, `gc`, `repair` and `upgrade` adds one small entry file under `log/`, in folders of 1,000, and 0.12 deletes none. A small team may write about 13,000 a year and an hourly snapshot job with CI 50,000 or more (an estimate, not measured). The format reserves `log_base` so a later release can prune without changing it |
| After `upgrade` | The old copy of the packs and large files stays a month, so the repository counts twice against the quota until `gc` forgets it. `upgrade` cannot be undone with an older version |
| After `repair` rebuilt the large-file index | `gc` never sweeps an unnamed large file that is older than the rebuild, so the originals the rebuild copied stay and use quota. This is what keeps a folder that was missing at that moment from being deleted when it comes back |
| A library restored to an older state | Every clone notices the log went backwards and refuses to push until you run `doctor <url> --accept-rollback`; clones that have the newer commits can push them again |
| Large files (snapshot tool) | A file no copy and no source can supply any more is recorded as **lost** when a push needs it; the run ends in an error naming it, and `restore`, `payload verify` and `payload gc` say it. An unpushed snapshot older than about 90 days of log entries can lose its uploads (`gc` sweeps unnamed uploads); the next push uploads them again, and data is lost only if the source files are gone too |
| `payload gc --payload-delete` | Takes unused objects out of use at once; a restore still finds them for a month. It needs `--vault <the long-lived vault>`, so that unpushed snapshots count. A deleted branch that a scheduled vault still pushes comes back |
| Many people pushing at once | A push makes 100 to 250 requests; the second of two pushes to one branch is answered `fetch first`, as with any git server |
| Shallow and partial clones | `--depth`, `--filter` and the like are ignored, with a note: everything is downloaded |
| Permissions | On Seafile Professional, do not set per-folder permissions inside a repository: hidden folders are not seen, `upgrade` runs only as the library's owner (on a library a group owns it warns and asks), `payload gc --payload-delete` runs only as the library's owner, and `gc` deletes no folder for an account that is not the owner (it leaves the old copy of the refs for the owner's next `gc`) |
| Library history | It is the only undo on the server. With it off, any loss is final |
| Server limits | About 3,000 requests a minute per account; a big job slows down, there is no client-side cap. Deadlines rest on the server's times, so a clock step on the server frees early or late |

## The file store (`sfblob`)

A numbered copy `<sha> (N)` that the server makes in `blobs/` is freed by `free` (in its weekly sweep), never by the name the server gave: it is renamed to `<sha>.dup-<run>-<k>`, which no one uses again, and deleted by that name once the object under its own name is proved by a listing or by its hash; a copy that cannot be proved is kept and said. Windows-hostile names (`CON`, `a:b`) are stored and reported when they cannot be restored on Windows. Only the modification time and the executable bit are kept; permissions, owners, ACLs and extended attributes are not.

- **S1, reduced in 0.12 (security): a shared `sfblob` store and the files another account wrote.** `sfblob get .` (the whole of home) puts **only your own files** in place; every file another account wrote goes under `~/<store>-from-<account>/`, with its path below it, and the `get` says so. `sfblob get NAME` (a folder or a root you named) puts another account's files in place too, **except** under a name that starts with a dot or in a startup, profile or program folder (`AppData`, `Library`, `Start Menu`, `Startup`, `PowerShell`, `bin`, `Desktop`), and a loose file at the top of home you did not name: those go under `~/<store>-from-<account>/` as well. A file whose writer the server did not name counts as another account's. Another account's file never gets the execute bit, with `-o DIR` too. Nothing is kept on the machine: it is worked out from the store (the account that wrote each layer, as the server says it) at every `get`. Left open: a name you type is trusted, so `get docs` takes another account's ordinary files in `docs`; and the list of risky names is a list (it is the second line of defence, not the first: `get .` takes none of them).

## Rare cases

- **A Python started with UTF-8 mode forced off** (`-E`, `-I` or `-X utf8=0`) under a locale that is not UTF-8 cannot push a branch or tag with non-ASCII characters; the helper says so. A snapshot and `sfblob` refuse to run there. The launchers in `bin/` force UTF-8 mode, so this applies to a Python you start yourself.
- **A small file written twice within one second, with the same size and its old time put back** (a program that restores times): on Linux and macOS git cannot tell, so a snapshot keeps the first content until the file changes again.
- **A new branch or tag sent twice** cannot leave a `name (1)` in format 2 (names are not files in `refs/`).
- **A very late or repeated request** (a proxy that buffers or retries): the server sets no deadline, and an upload fed slowly for an hour was still accepted. The log makes a late write harmless to refs; it can still land a pack nobody names, which `gc` sweeps.
- **A pack stored damaged at exactly the right size**: the log records each pack's hash, `doctor` and `repair` find it; a push proves packs by size only.
- **A damaged LFS object of 1 GiB or more** is not repaired in place: delete the damaged file by hand in the library and push again.
- **A branch no clone holds any more**, after `gc --full`: its commits are kept for a month in a pack the log has retired, but no command brings the branch name back. Restore the library from its history, or `git push` the commit from any clone that still has it.
- **Memory-mapped writes on Windows** (numpy memmap, SQLite, LMDB) do not change a file's size or time, so a snapshot keeps the old bytes; `--payload-rehash` finds them.

- **`repair` is smaller than the design.** It mends a lost pack or ref from the packfiles the log has retired but not yet forgotten (no clone needed), and otherwise from a clone you have, on whole evidence only (never from one failed transfer or one listing). It does **not** search the library's trash or a damaged log's other history, and does not look for lost large files; run `git seafile-snapshot payload verify` and restore from a clone. Those recoveries are not built.

## To keep your work safe

1. Update every machine to the same version before you run `upgrade`.
2. Several people can push; do not keep the remote's library in desktop sync or edit it in the web interface.
3. Connect directly to one Seafile server.
4. Keep library history (7 to 30 days or more).
5. Run `doctor <url>` after anything strange, and `gc <url>` when a push suggests it.
6. Keep another full clone somewhere else.
