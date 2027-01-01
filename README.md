# git-remote-seafile

[![CI](https://github.com/tkittich/git-remote-seafile/actions/workflows/ci.yml/badge.svg)](https://github.com/tkittich/git-remote-seafile/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

Use your private Seafile server (Community or Professional Edition 13.0) as a direct HTTPS Git remote, whole-tree backup destination, and verifiable file store — without putting working trees into Seafile desktop sync.

### Which tool do I use?

Three tools ship in one package and share one login:

| Need | Tool | Short form |
| :--- | :--- | :--- |
| Push/clone Git repositories (`git clone`, `git push`, `git pull`) + Git LFS | `git-remote-seafile` | — |
| Versioned whole-folder backups (`.env`, gitignored & multi-GB files included) | `git seafile-snapshot` | `sfsnap`, `git sfsnap` |
| Keep large files/folders on Seafile by name, verified, with `undo` | `seafile-blob` | `sfblob`, `git-seafile-blob` |

> [!IMPORTANT]
> **Upgrading from an earlier version?**
> - **From 0.12:** reinstall and see [UPGRADING.md](UPGRADING.md#release-by-release) (9 legacy `git seafile-snapshot` options were removed in 0.13).
> - **From 0.10 or 0.11:** update every machine first, read [UPGRADING.md](UPGRADING.md), then run `git-remote-seafile upgrade <url>` (or `git-remote-seafile upgrade seafile://<library> --all`) and `sfblob upgrade` once.

---

## Quick Start

```bash
# 1. Install (includes git-remote-seafile, git-seafile-snapshot / sfsnap, and sfblob)
uv tool install git+https://github.com/tkittich/git-remote-seafile.git
#    or: pipx install git+https://github.com/tkittich/git-remote-seafile.git

# 2. Verify login and destination (uses the signed-in Seafile desktop client if present)
git-remote-seafile doctor seafile://code/myproject

# 3. Use it like any other Git remote (from an unsynced folder)
cd ~/code/myproject
git remote add origin seafile://code/myproject
git push -u origin main

# On another machine (install and sign in there too)
git clone seafile://code/myproject
```

- **Library setup:** A push does not create the Seafile library (`code`), but `git-remote-seafile doctor seafile://code/myproject --create-library` creates it with 30 days of history. Leave it **unsynced** in the desktop client.
- **No desktop client?** Run `git-remote-seafile login`, or set `SEAFILE_SERVER` and `SEAFILE_TOKEN` (see [USER_GUIDE.md §6](USER_GUIDE.md#6-authentication--configuration)).
- **Not a Git server:** Read [LIMITATIONS.md](LIMITATIONS.md) before relying on it.
- **Installing from source:** `pip install -e .` (prebuilt wheels/sdists are on [GitHub Releases](https://github.com/tkittich/git-remote-seafile/releases)).

---

## Critical Rule: Keep Working Trees Out of Seafile Sync

> [!CAUTION]
> **Keep active Git repositories and snapshot vaults outside any folder watched by the Seafile desktop client** (e.g. use `C:\code\myproject` or `~/code/myproject`, never `~/Seafile/...`).
>
> `git-remote-seafile` talks directly to Seafile over HTTPS (`/api2`). Letting the desktop sync client watch `.git/` causes lock races, continuous re-indexing, and `(SFConflict ...)` corruption.
>
> If you must keep a remote inside a synced library, place it in an ignored subfolder (e.g. `seafile://Documents/seafile-git/myproject`) and list that folder in `<library-root>/seafile-ignore.txt` (at the library root, before anything is synced). A dedicated unsynced library is simpler and safer — see [USER_GUIDE.md](USER_GUIDE.md).

---

## Commands at a Glance

### Git remote helper (`git-remote-seafile`)

| Command | What it does |
| :--- | :--- |
| `git-remote-seafile login [server] [--user NAME]` | Sign in (2FA supported) and store the API token in Git's credential store or `~/.git-seafile.json` (`--store`). |
| `git-remote-seafile doctor [url] [--create-library] [--set-history DAYS]` | Check login, settings, URL guards, branch/tag reads, write access, LFS config, library history, and conflict copies. |
| `git-remote-seafile gc <url> [--full]` | Reclaim space after retired deletions and merge small packs (`--full` archives unreachable commits for 1 month). |
| `git-remote-seafile upgrade <url> [--all] [--dry-run] [--yes] [--no-backup]` | Upgrade pre-0.12 repositories (`--all` scans a library or folder; backs up to `<name>.pre-0.12` first). |
| `git-remote-seafile repair <url> [--dry-run]` | Restore a missing packfile from retired packs or your local clone. |
| `git-remote-seafile lfs-setup [url]` | Configure Git LFS in the current repository to store large assets in Seafile. |
| `git-remote-seafile lfs-transfer <url>` | Internal Git LFS custom transfer agent (invoked automatically by `git-lfs`). |
| `git-remote-seafile set-head <url> <branch>` | Set the remote's default branch (`HEAD`) after verifying it exists. |
| `git-remote-seafile desktop-url <path>` | Convert a local Seafile-synced directory path to a `seafile://` URL. |
| `git-remote-seafile version` | Show the installed version. |

### Whole-tree snapshots (`git seafile-snapshot` / `sfsnap`)

`.gitignore`d files (`.env`, local databases, build artefacts) never enter Git commits. `git seafile-snapshot` captures the entire working tree byte-exact into a separate vault repository and pushes it to Seafile — without touching your source directory (the project's own `.git` folder is not captured, so keep pushing your commits as usual).

```bash
cd C:/code/myproject

# Snapshot into C:/code/myproject-vault and push (infers seafile://code/myproject-vault)
git seafile-snapshot

# Preview without pushing or changing remembered settings
git seafile-snapshot --dry-run

# Restore byte-exact into a fresh folder
git seafile-snapshot restore --remote seafile://code/myproject-vault \
    --into C:/restore/myproject
```

- **Zero-config repeats:** Destination, branch, and exclusions are remembered in the vault after the first run, so scheduled jobs can run bare `git seafile-snapshot` (`--json` + `--exit-warnings` for monitoring, `drill` to test restores end-to-end).
- **Automatic large-file handling:** Multi-MB incompressible files bypass Git and upload by SHA-256 directly (`--no-payload` disables it; `payload gc` / `payload verify` manage them).
- **Note on `.git` and secrets:** Snapshots capture `.env` and keys by design (push only to a private library), and do **not** back up `.git` history — keep using `git push` for commits and branches.
- **Help tip:** `git seafile-snapshot -h` or `git-seafile-snapshot --help` (`git` intercepts `--help` on subcommands). See [SNAPSHOT_GUIDE.md](SNAPSHOT_GUIDE.md) and [PAYLOAD.md](PAYLOAD.md).

### Verifiable file store (`sfblob`)

Store photos, datasets, or documents on Seafile by name, verify every download by SHA-256, and undo mistakes.

```bash
sfblob init seafile://data/blobs        # once: name a store (a folder nothing else uses)
sfblob put photos/ notes.txt            # upload new/changed files
sfblob ls photos                        # list stored paths
sfblob get photos/2019 -o restore/      # download and verify SHA-256
sfblob delete photos/2019               # hide now (`sfblob undo` restores within the wait window)
sfblob free                             # reclaim space once the delete wait window has passed
sfblob status                           # check store health and next actions
```

See [SFBLOB_GUIDE.md](SFBLOB_GUIDE.md) before relying on it for shared or long-term storage.

---

## Why This Exists

Syncing `.git/` through Seafile's desktop client causes continuous re-indexing on every commit, cross-machine `.git/*.lock` freezes, and `(SFConflict ...)` corruption. `git-remote-seafile` talks directly to Seafile's Web API (`/api2`) instead:
- **Zero daemon churn** and automated pre-flight guards against synced-folder mistakes.
- **Packfile transport & streaming Git LFS:** Multi-GB transfers stream in < 1 MiB of memory.
- **Safe concurrency:** Write-once log entries read back before confirming, so concurrent pushes cannot clobber each other (`fetch first`) and failed pushes leave no lock to clean up. Supports SHA-1 and SHA-256 repositories and honest `--dry-run`.

> [!NOTE]
> Every push adds a packfile pair. When small packs accumulate, the helper suggests running `git-remote-seafile gc <url>` to merge them. (`gc <url> --full` archives unreachable commits instead.)

```mermaid
flowchart TD
    A["Developer Worktree<br/>C:/code/myproject<br/>(Unsynced Folder)"] -->|"git push / fetch"| B["git-remote-seafile<br/>Git Remote Helper"]
    B -->|"REST API (/api2)"| C["Seafile Server<br/>https://seafile.example.com"]
    C -->|"Stores packfiles and the log"| D["Seafile Library: code<br/>/myproject/"]

    style A fill:#4a5568,stroke:#2d3748,stroke-width:2px,color:#fff
    style B fill:#2b6cb0,stroke:#2d3748,stroke-width:2px,color:#fff
    style C fill:#2f855a,stroke:#2d3748,stroke-width:2px,color:#fff
    style D fill:#2d3748,stroke:#1a202c,stroke-width:2px,color:#fff
```

**Right tool for the job?** It is a private storage and transport backend, not a forge (no PRs/CI) — pair it with GitHub/GitLab/Gitea (`git remote set-url --add --push`) if you want both. Nine alternative setups and why each fails are compared in [ALTERNATIVES.md](ALTERNATIVES.md).

---

## Documentation

**Use it:**
[USER_GUIDE.md](USER_GUIDE.md) · [Known Limitations](LIMITATIONS.md) · [SNAPSHOT_GUIDE.md](SNAPSHOT_GUIDE.md) · [SFBLOB_GUIDE.md](SFBLOB_GUIDE.md) · [AUTOMATION.md](AUTOMATION.md) · [UPGRADING.md](UPGRADING.md) · [CHANGELOG.md](CHANGELOG.md)

**Run it & fix it:**
[RUNBOOK.md](RUNBOOK.md) (includes `tools/seafile_doctor.py` for diagnosing desktop-synced repos) · [SECURITY.md](SECURITY.md)

**Design & specs:**
[DESIGN.md](DESIGN.md) · [SNAPSHOT.md](SNAPSHOT.md) · [PAYLOAD.md](PAYLOAD.md) · [ALTERNATIVES.md](ALTERNATIVES.md) · [ROADMAP.md](ROADMAP.md)

**Contribute:**
[CONTRIBUTING.md](CONTRIBUTING.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

> **Maintenance mode (soft):** Fixes require a failing test first; structural or behavioral changes require a written design and maintainer approval ([CONTRIBUTING.md](CONTRIBUTING.md#maintenance-mode-soft)). Only the current release is supported.

---

## Acknowledgments & Authorship

Built upon ideas from [git-remote-dropbox](https://github.com/anishathalye/git-remote-dropbox), [git-remote-gcrypt](https://spwhitton.name/tech/code/git-remote-gcrypt/), [git-remote-s3](https://github.com/jason-riddle/git-remote-s3), the [Git Remote Helpers](https://git-scm.com/docs/git-remote-helpers) and [Git LFS Custom Transfer](https://github.com/git-lfs/git-lfs/blob/main/docs/custom-transfers.md) specs, and [Seafile Web API v2](https://manual.seafile.com/develop/web_api_v2/).

Authored primarily with generative AI assistance alongside human architectural design, forensic diagnostics, and verification by [@tkittich](https://github.com/tkittich), tested across Ubuntu, Windows, and macOS plus live Seafile CE and Pro containers. Licensed under the [Apache License, Version 2.0](LICENSE).
