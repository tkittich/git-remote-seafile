# Limitations: read this before deciding to use this tool

This page is about **v0.10.21**. A Seafile server stores files and runs no git. It has no "change this only if nothing else changed", no lock it enforces, and no deadline for a request already sent. This tool does what a client can do on top of that. It **cannot give the guarantees of a git server**. If you need those, use a git server.

"Not guaranteed" means a way to lose something is known. "No known loss" is not a proof.

## Supported setups

| Setup | Status |
|---|---|
| One Seafile server (CE or Pro 13.0), reached directly; one person or several, including pushes at the same moment | Supported: the lock makes them take turns, and a branch that changed meanwhile is not overwritten |
| Unusual timing or networks (a very slow or stalling link, a machine that sleeps mid-push) | Mostly works; see "Rare cases": the lock is not an absolute guarantee, and some of it (deleting a branch) rests on the lock alone |
| Another server version, a cluster, another storage backend | Untested |
| A caching proxy in front of the API or file downloads | **Not supported** |
| Seafile desktop sync on the library that holds the remote | **Not supported** |
| Clients older than v0.10.9 on the same repository | **Not supported** |
| Editing, deleting or restoring the repository's files in the web interface while in use | **Not supported** |

## What was tested

On single CE and Pro 13.0.29 containers, from one machine: pushes at once to different branches and to one branch, pushes killed partway, `gc` beside pushes, and Git LFS push, pull and repair. Every push that reported success was found in a fresh clone.

For v0.10.14, in the same containers: six simulated users, each with its own home directory, pushing, deleting and tidying one repository for ten minutes over a slowed network, and over one with long stalls and lost requests and replies; five users pushing Git LFS files at once; and a push stalled past its lock while another user pushed. For v0.10.16: the same drill with each user's clock wrong by minutes to a day (locks and tidying held), a push stalled past its lock with the two clocks 5 minutes apart and with one a day off, and the `--payload-view-replace` proofs on both containers. This does not cover several real machines, a real wide-area network, the server's limit of 3,000 requests a minute per account, large repositories, proxies or clusters.

## Everyday limits

| What | Limit |
|---|---|
| `unlock --force` | Watches the lock for one lease and refuses if it is renewed. A push stalled for that long still looks abandoned and can then collide with yours |
| Many people pushing at once | They queue. A push makes 100 to 250 requests, so over a slow link six people at once each waited one to three minutes. Pushing to a shared branch is then often answered `fetch first`, as with any git server |
| Machines on v0.10.13 or older | They overwrite a branch without the condition, so one of them can still undo another's push after a stall. Upgrade every machine |
| `push origin :branch` (delete a remote branch) | Refused if the branch moved since your push began. If the request itself is delayed or repeated on the way, it can remove a branch pushed again under that name |
| Shallow and partial clones | `--depth`, `--filter` and the like are ignored, with a note: everything is downloaded |
| `git seafile-snapshot --payload-gc --payload-delete` | Safe beside snapshots from other machines only when every machine that runs it is 0.10.10 or later: an older one deletes at once and can remove an object just reused, and cannot restore from a set-aside copy. A deleted branch that a scheduled vault still pushes comes back. It stops when a branch or tag it recorded was lost, but compares only with the last delete run: one created and lost in between, or lost before `payload/gc-seen.json` was removed, goes unnoticed; so does a loss accepted by a run of v0.10.10 or older |
| `gc` | Removes no unused objects: a repository does not shrink after branches are deleted or history rewritten, and **secrets pushed once stay**, until `gc --prune` |
| `gc --prune` | Drops, in a later run, what no branch or tag reaches, so a mistaken deletion becomes permanent. A push stalled for longer than the grace period can lose what it needs (it is still in that clone). A dropped secret stays in the library's history until that expires |
| Permissions | On Seafile Professional, do not set per-folder permissions inside a repository: hidden folders are not seen |
| Library history | It is the only undo on the server. With it off, any loss is final |

## Rare cases

These need unusual timing or an unusual setup. They are listed so that you know the lock is not a guarantee.

- **A view build** takes one lock for the vault's views, so two refreshes of one name queue (or the second stops with a message). A file added to a view in the moments between the check and the delete can also be removed. It is in the library's trash and can be restored (web interface, Trash) only while library history is on; with history off it is gone (measured on CE 13.0).
- **An old answer from the server** (a caching proxy, a lagging cluster node): two clients can both hold the lock, one can remove the other's live lock, and an old answer about a branch can let an update replace a newer one. Its commits remain in the pusher's clone.
- **A very late or repeated request** (a proxy that buffers or retries, a network stall): the server sets no deadline. In a test, an upload fed slowly for 62 minutes was still accepted. A late branch delete can remove newer work. A late update of an existing branch is refused by the server if the branch changed, but brings back one that was deleted meanwhile.
- **A machine that sleeps in the middle of a push** can wake after another push took the lock. Its update of a branch that changed meanwhile is refused (it leaves a file such as `main (SFConflict ...)`, ignored with a warning; delete it in the web interface). It can still bring back a branch deleted meanwhile, or carry out its own pending delete.
- **Branch names that are folders** (`a` beside `a/b`) are refused after asking the server. For an update of an existing branch, a folder appearing between that question and the write would still be replaced; that needs the branch deleted and `a/...` created while your push holds the lock (an older client without it, or the web interface).
- **A new branch or tag sent twice** (a retrying proxy, two creators without the lock) can leave a file such as `main (1)` beside it. It is ignored with a warning; delete it in the web interface.
- **A system locale that is not UTF-8, with Python's UTF-8 mode off** (unusual: Python normally switches it on in the C locale): a branch or tag with non-ASCII characters cannot be pushed; the push fails with an encoding error. Set `PYTHONUTF8=1` or use a UTF-8 locale.
- **Pushes that remove the last branch under a folder** (`feature/x`) also remove the folder; a repeated request can remove a branch created there since.
- **A failed upload check** removes only packs this push uploaded (a name absent from the listing taken before the push) and any pack the check's own listing (read after the upload) shows at the wrong size, and only while the push still holds the lock. A name the check's listing could not show is left. What can still be removed is a pack with the same name (the same objects) that a writer ignoring the lock, an older client than v0.10.9, uploaded in between.
- **Repairing a damaged object** (Git LFS or snapshot payload; one listed at another size than it should have) overwrites it in one server operation with bytes proven to hash to its name, from 0.10.18: nothing is deleted or renamed, so two machines repairing at once both write the same bytes. A name that is a folder is never overwritten and the object is reported not stored. A rename that loses a race leaves a numbered copy such as `... (1)`; those copies are left alone, so they cost space and nothing else; delete them by hand when you see them. An object of 1 GiB or more is not repaired in place (a chunked overwrite beside a second writer was measured to fail about half the time): the run says so and names the file to delete by hand. Measured with two writers at once on the same bytes: CE at 4 KiB; Professional at 4 KiB, 4 MiB, 200 MiB (3 runs) and 900 MiB (1 run), none leaving the object missing or wrong; the snapshot tool needs one object of free scratch space for the private copy it verifies before uploading. An older machine still deletes and renames when it repairs, so upgrade every machine that pushes.
- **A push whose connection dies** while the branch is being written reads the branch once: if it holds your commit the push reports success (with a note), otherwise it says what it found, and the write is never resent. If that read also fails, or the connection dies at another point, it may report an error although it succeeded: fetch before retrying.
- **A library restored to an older state** takes branches back with it; clones that have the newer commits can push them again.

## To keep your work safe

1. Use v0.10.14 or later on every machine; do not use 0.11 (not released).
2. Several people can push; do not use `unlock --force` unless that other push has really stopped, and do not keep the remote's library in desktop sync or edit it in the web interface.
3. Connect directly to one Seafile server.
4. Keep library history (7 to 30 days or more).
5. Keep another full clone somewhere else.
