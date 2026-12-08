# Limitations: read this before deciding to use this tool

This page is about **v0.10.13**. A Seafile server stores files and runs no git. It has no "change this only if nothing else changed", no lock it enforces, and no deadline for a request already sent. This tool does what a client can do on top of that. It **cannot give the guarantees of a git server**. If you need those, use a git server.

"Not guaranteed" means a way to lose something is known. "No known loss" is not a proof.

## Supported setups

| Setup | Status |
|---|---|
| One Seafile server (CE or Pro 13.0), reached directly; one person or several, including pushes at the same moment | Supported: the lock makes them take turns |
| Unusual timing or networks (a very slow or stalling link, a machine that sleeps mid-push) | Mostly works; see "Rare cases": the lock is not an absolute guarantee |
| Another server version, a cluster, another storage backend | Untested |
| A caching proxy in front of the API or file downloads | **Not supported** |
| Seafile desktop sync on the library that holds the remote | **Not supported** |
| Clients older than v0.10.9 on the same repository | **Not supported** |
| Editing, deleting or restoring the repository's files in the web interface while in use | **Not supported** |

## What was tested

On single CE and Pro 13.0.29 containers, from one machine: pushes at once to different branches and to one branch, pushes killed partway, `gc` beside pushes, and Git LFS push, pull and repair. Every push that reported success was found in a fresh clone. This does not cover several real machines, slow or unreliable networks, proxies or clusters.

## Everyday limits

| What | Limit |
|---|---|
| `unlock --force` | Watches the lock for one lease and refuses if it is renewed. A push stalled for that long still looks abandoned and can then collide with yours |
| `push origin :branch` (delete a remote branch) | If the request is delayed or repeated, it can remove a branch pushed again under that name |
| `git seafile-snapshot --payload-gc --payload-delete` | Safe beside snapshots from other machines only when every machine that runs it is 0.10.10 or later: an older one deletes at once and can remove an object just reused, and cannot restore from a set-aside copy. A deleted branch that a scheduled vault still pushes comes back. It stops when a branch or tag it recorded was lost, but compares only with the last delete run: one created and lost in between, or lost before `payload/gc-seen.json` was removed, goes unnoticed; so does a loss accepted by a run of v0.10.10 or older |
| `gc` | Removes no unused objects: a repository does not shrink after branches are deleted or history rewritten, and **secrets pushed once stay**, until `gc --prune` |
| `gc --prune` | Drops, in a later run, what no branch or tag reaches, so a mistaken deletion becomes permanent. A push stalled for longer than the grace period can lose what it needs (it is still in that clone). A dropped secret stays in the library's history until that expires |
| Permissions | On Seafile Professional, do not set per-folder permissions inside a repository: hidden folders are not seen |
| Library history | It is the only undo on the server. With it off, any loss is final |

## Rare cases

These need unusual timing or an unusual setup. They are listed so that you know the lock is not a guarantee.

- **An old answer from the server** (a caching proxy, a lagging cluster node): two clients can both hold the lock, one can remove the other's live lock, and a branch update can be lost. Its commits remain in the pusher's clone.
- **A very late or repeated request** (a proxy that buffers or retries, a network stall): the server sets no deadline. In a test, an upload fed slowly for 62 minutes was still accepted. A late branch delete can remove newer work. A late update of an existing branch is refused by the server if the branch changed, but brings back one that was deleted meanwhile.
- **A machine that sleeps in the middle of a push** can wake after another push took the lock. Its update of a branch that changed meanwhile is refused (it leaves a file such as `main (SFConflict ...)`, ignored with a warning; delete it in the web interface). It can still bring back a branch deleted meanwhile, or carry out its own pending delete.
- **Branch names that are folders** (`a` beside `a/b`) are refused after asking the server. For an update of an existing branch, a folder appearing between that question and the write would still be replaced; that needs the branch deleted and `a/...` created while your push holds the lock (an older client without it, or the web interface).
- **A new branch or tag sent twice** (a retrying proxy, two creators without the lock) can leave a file such as `main (1)` beside it. It is ignored with a warning; delete it in the web interface.
- **Pushes that remove the last branch under a folder** (`feature/x`) also remove the folder; a repeated request can remove a branch created there since.
- **A failed upload check** removes packs the push believes are its own, judged from one listing.
- **Two machines repairing one damaged object at exactly the same moment** (Git LFS or snapshot payload) can still leave it only under a numbered name such as `... (1)`, or report it not stored: the server can tell both that they got the same name, so a reply does not prove which copy is whose (the replies are measured; the loss is reasoned, not reproduced). Run the push or snapshot again from one machine. The repair also relies on current answers from the server.
- **A push whose connection dies** may report an error although it succeeded: fetch before retrying.
- **A library restored to an older state** takes branches back with it; clones that have the newer commits can push them again.

## To keep your work safe

1. Use v0.10.9 or later on every machine; do not use 0.11 (not released).
2. Several people can push; do not use `unlock --force` unless that other push has really stopped, and do not keep the remote's library in desktop sync or edit it in the web interface.
3. Connect directly to one Seafile server.
4. Keep library history (7 to 30 days or more).
5. Keep another full clone somewhere else.
