# Security Policy

`git-remote-seafile` handles two things worth protecting: the contents of your repositories, and a
Seafile **account token** that is a bearer credential for every library that account can reach. This
document describes how credentials are handled, what the helper does and does not defend against,
and how to report a problem.

The protocol-level threat model — what the log guarantees, what a malicious server can do, and what
the wire protocol assumes — is in [DESIGN.md](DESIGN.md) §6. This file covers deployment and
reporting.

---

## Reporting a Vulnerability

Please **do not open a public issue** for a security problem.

Use GitHub's private vulnerability reporting on
[tkittich/git-remote-seafile](https://github.com/tkittich/git-remote-seafile)
(*Security* → *Report a vulnerability*). If that is unavailable, open a minimal issue asking for a
private channel and include no details.

Please include: the version (`git-remote-seafile version`), the platform, the command that triggers
the problem, and what you expected instead. A proof of concept is welcome but not required.

This is a small project maintained by volunteers; there is no bug bounty and no formal SLA. What you
can expect is an acknowledgement, an honest assessment of whether the report is in scope, and a
fix or a documented limitation. Credit is given in the release notes unless you ask otherwise.

---

## Supported Versions

Only the most recent release receives security fixes. The project is pre-1.0 and does not maintain
back-branches.

| Version | Supported |
|---|---|
| Latest release | Yes |
| Anything older | No — upgrade first |

---

## Credentials

### Where a token can come from

The helper resolves credentials through four sources, tried in this order and stopping at the first
that yields **both** a server and a token:

1. **Environment variables** — `SEAFILE_SERVER` and `SEAFILE_TOKEN`.
2. **Configuration file** — `~/.git-seafile.json`, a plain JSON file with `server` and `token` keys.
3. **The local Seafile desktop client** — the `accounts.db` SQLite database written by the client,
   read read-only.

4. **Git's credential store** — `git credential fill`, last (or before the desktop client when the
   config file says `credential_store: git`). It only ever asks for an entry named `seafile-token` or
   `seafile-token+<account>`, so a Git or GitLab password for the same host is never asked for, sent or
   erased; an answer under another name is ignored. It never prompts (askpass programs and Git
   Credential Manager's interactive modes are switched off) and a helper that hangs is killed, with its
   child processes, after 20 seconds. The token travels on git's standard input only, never in an
   argument or environment variable. `reject` is sent only for an entry we asked for, after a `401`.

Nothing else is consulted. The helper writes a credential in exactly two cases, when you ask it
to: `git-remote-seafile login` ([below](#signing-in-with-login)), which saves the token to git's
credential store, or to the file when git has none.

### A token is only sent to the server it names

This is the single most important property here, and it is enforced rather than advised:

- **Scope is the authority (host and port), not the path.** A server set as
  `https://corp.example.com/seafile` (a Seafile behind a reverse proxy under a path, see
  [USER_GUIDE.md](USER_GUIDE.md) section 7.1) receives the token for requests under that path;
  a different host or port never does.
- **`SEAFILE_TOKEN` is used only when `SEAFILE_SERVER` is also set**, and only when that server
  matches the server in the remote URL. A bare `SEAFILE_TOKEN` is **ignored**, with a message on
  `stderr` naming the omission.
- **The `token` key in `~/.git-seafile.json` is likewise used only when `server` is present** in the
  same file and matches.

The reason is a confused-deputy attack that this project shipped and then fixed. A URL is
attacker-chosen — it can arrive from a README, a submodule, a CI variable, or a colleague — while the
credential is not. Adopting a bare token for whatever host the URL happened to name meant that
`git clone` against a host the user had never heard of posted their Seafile token to it on the first
request. Requiring the server to be named explicitly makes the two halves agree before anything
leaves the machine.

The practical consequence for CI: **set both variables**. A job that exports only `SEAFILE_TOKEN`
will fail to authenticate, by design.

### Plain HTTP

A token sent over plain `http://` is readable by anything on the network path. Because the scheme is
the user's choice in the URL, the helper **warns on every adoption** rather than refusing — naming
the server the token is about to travel to, on `stderr`. Loopback (`localhost` or a loopback address, not a name that starts with `127.`) is exempt: a desktop client on
`http://localhost` is not on a network path, and warning on every operation there would train users
to ignore the message.

If you see that warning against a remote server, use `https://`.

### File permissions

`~/.git-seafile.json` is **plaintext**. On POSIX systems the helper checks the file mode and warns if
it is accessible to anyone but you; the fix is:

```bash
chmod 600 ~/.git-seafile.json
```

On Windows the file inherits the ACL of your user profile; no separate check is performed. If you
would rather not keep a long-lived token on disk at all, prefer the desktop client's `accounts.db`
(the helper reads it read-only) or a CI secret injected as environment variables.

### Signing in with `login`

`git-remote-seafile login` is the one command that handles a password and the one that writes
`~/.git-seafile.json`. What it does, and what it does not:

- The password is read from the terminal without echo, sent once to the server's own
  `/api2/auth-token/` endpoint, and dropped. It is never stored, logged, printed or placed on a
  command line, so unlike the `curl -d` recipe it replaces it does not end up in your shell history.
- It refuses to run without a terminal, and it refuses a plain `http://` server other than loopback
  **before** asking for the password: a password sent over HTTP can be read on the way. Loopback means
  `localhost` or a loopback *address* (`127.0.0.0/8`, `::1`); a name that merely starts with `127.`
  (`127.example.com`) is a public name and is refused.
- It never follows a redirect. A 307 or 308 re-sends the request body, which is the password, to
  whatever host the answer names, and the token that host returned would be saved as this server's, so
  any 3xx ends the login with a message naming the target (use the address the server answers on).
- A two-factor code, when the server asks for one, goes in the `X-SEAFILE-OTP` header of a second
  request.
- The token is written to a temporary file in your home directory and renamed into place, so an
  interruption cannot leave half a token. On POSIX the file is mode 0600; on Windows it inherits the
  ACL of your profile. Other keys already in the file are kept. The file holds one account, so
  signing in to another server replaces the first, with a note.
- The token is then used exactly like a hand-written one: only for the server it names
  ([above](#a-token-is-only-sent-to-the-server-it-names)). Revoke it from the Seafile Web UI
  (*Settings* -> *API Token*).

### Transfer links and where the token goes

A download or upload link is server output. The account token is attached to a file transfer only
when the link's host is the API server's, and that comparison is made with the parser the connection
itself uses (urllib3), because `urlparse` and urllib3 read `http://other\@api-host/` differently --
the first sees `api-host`, the second connects to `other`. A link whose authority holds a backslash,
userinfo or a control character is refused outright, and a link to any other host is sent through a
session that carries no `Authorization` header. A transfer link's path is itself a short-lived
bearer token, so a failed transfer is reported by origin only and URL passwords are masked in every
message that names the URL. What a server said in an error is shown as one printable line of at most
200 characters: control characters (terminal escape sequences) become `?`, and the account token and
the link's path and query are removed if the server echoed them.

The helper also treats what a repository holds as hostile: pack names are lowercase hex only, a ref
whose listed size is over 4 KiB is not read, text files declared over 16 MiB are refused, and the
snapshot tool's restore refuses a manifest path that reaches `.git` or the reserved directory, in any
spelling (including code points HFS+ ignores) and through a link.

### Credentials on a shared machine

Anything that can read your environment or your home directory can read your token, and a Seafile
token typically grants read/write to every library the account can see — not merely the repository
being pushed to. Treat it as you would an SSH private key. Revoking it is done from the Seafile Web
UI (*Settings* → *API Token*).

---

## Transport Security (TLS and proxies)

The helper makes **no TLS decisions of its own**. There is deliberately no `verify` option, no
`--insecure` flag, and no configuration key that disables certificate validation: a switch like that
is only ever reached for by someone who has already decided to stop checking, and it would then
apply to every subsequent operation.

That means certificate trust and proxying come entirely from the environment, via the standard
variables the underlying HTTP library honours:

| Variable | Effect |
|---|---|
| `REQUESTS_CA_BUNDLE` | Path to a CA bundle file. The usual answer for a **self-hosted instance with a private CA**. |
| `SSL_CERT_FILE` | Path to a CA bundle, honoured as an alternative to the above. |
| `HTTPS_PROXY` / `HTTP_PROXY` | Proxy URL for outbound requests. |
| `NO_PROXY` | Comma-separated hosts that bypass the proxy — **set this to include your Seafile host** if it is on the internal network. |

Example, for a self-hosted server with an internal CA:

```bash
export REQUESTS_CA_BUNDLE=/etc/ssl/certs/company-ca.pem
export NO_PROXY=seafile.internal.example.com
```

Two notes on why this is the right shape:

- **A private CA is the common case for self-hosted Seafile**, not an edge case. Pointing
  `REQUESTS_CA_BUNDLE` at the CA is the supported path; the unsupported path is disabling
  verification.
- **Git's own `http.sslCAInfo` is not read.** The helper is a separate process from `git-http-fetch`
  and does not inherit Git's TLS configuration, so a setup that works for a GitHub remote may still
  need the environment variable here. This is a frequent source of confusion and is worth checking
  first when a self-hosted server fails with a certificate error.

---

## Supply Chain

### The dependency floor

`git-remote-seafile` has exactly one runtime dependency, and `pyproject.toml`
requires **`requests>=2.32.4`**. That is a security floor, not a feature one. The
helper holds a Seafile token and runs inside every `git` invocation, so the
transport library's own credential handling is part of this tool's attack
surface — and each of the versions below closed a leak in it:

| Version | CVE | What it fixed |
|---|---|---|
| 2.31.0 | CVE-2023-32681 | The `Proxy-Authorization` header followed a redirect to a different host. |
| 2.32.0 | CVE-2024-35195 | `verify=False` set on a `Session` persisted into later requests made through that same `Session`. |
| 2.32.4 | CVE-2024-47081 | A crafted URL could leak `.netrc` credentials to a third party. |

The floor is *tested* rather than merely declared: the `min-deps` job in
`.github/workflows/ci.yml` pins exactly that version, installs it with
`--no-deps` so the resolver cannot quietly upgrade past it, and runs the whole
suite against it. Every other CI leg installs the latest release, so without
that job nothing would exercise the number this package claims to support.

Dependabot watches the workflow actions and deliberately does **not** raise this
floor. A bot moving a security floor is not a security review.

### Verifying a release artifact

Releases are published as GitHub Release assets: a wheel, an sdist, and a
`SHA256SUMS` file. Two checks are available, and they answer different
questions.

**Integrity — is this the file that was published?**

```bash
sha256sum --check SHA256SUMS     # macOS: shasum -a 256 -c SHA256SUMS
```

Run it in the directory holding both the checksum file and the downloads.

**Provenance — who built it, and from which commit?**

Each artifact also carries a build-provenance attestation, signed by the release
workflow's own identity:

```bash
gh attestation verify git_remote_seafile-<version>-py3-none-any.whl \
  --repo tkittich/git-remote-seafile
```

(`gh` needs to be recent enough to have the `attestation` command; a checksum is
the fallback when it is not.)

A checksum cannot answer the second question — anyone able to replace the file
can replace the checksum sitting beside it. The attestation records the
repository, the workflow, the commit and the digest, which is why it is the
check worth running for a program you are about to hand a token to.

---

## Threat Model

### What the helper protects against

| Threat | Mitigation |
|---|---|
| Credential disclosure to an unintended host via a crafted URL | A token is only used when its server is named and matches the remote (above) |
| Credential disclosure over a plaintext link | A warning on every adoption of a token over `http://` to a non-loopback host |
| A file in the working directory shadowing an import | The source-checkout launchers in `bin/` run Python with `-E` and filter the current directory out of the import path themselves (`-I` would also drop the user's own site-packages); the installed console scripts are started by the interpreter that installed them |
| A program in the working directory run in place of `git` or `python` (Windows looks there first) | Every entry point turns that lookup off for itself and for all it starts (`NoDefaultCurrentDirectoryInExePath`), and drops the empty entries of `PATH`, which mean the same folder. A `.` that you put into `PATH` yourself stays |
| A malicious or corrupted packfile installed locally | Strict packfile-name validation, `verify-pack`, and size verification against the remote listing |
| A server answering success for an upload that failed | Compaction re-lists the remote and requires every new packfile at its expected size before deleting anything |
| Two clients writing at once, or a stale client | Every change is a write-once log entry that counts only when it reads back as the writer's own bytes; every delete follows an entry that no longer names the file |
| An older version writing into an upgraded repository | The fence `upgrade` leaves (a marker, a placeholder pack, a never-expiring ticket) makes older versions fail without changing anything |
| A repository folder put back to an earlier state | Each clone remembers the newest log entry it has seen and refuses an older one until `doctor <url> --accept-rollback` |
| Silent data omission in a snapshot | The snapshot tool's excludes are opt-in and named, never silent |
| A substituted or mislabelled release download | Every release ships a `SHA256SUMS` file and a build-provenance attestation signed by the release workflow (above) |

### What it does not protect against

- **A malicious server operator.** They hold your content and can serve whatever they like.
  Validation detects a *corrupted* packfile, not a deliberately crafted history.
- **A compromised account or a second client using the same credentials.** The log is not an access control and
  per-account; two machines on one account are not distinguishable from each other.
- **An attacker with write access to the library.** They can delete files, or write log entries that
  look valid (the log is hash-checked, not signed).
- **An account that can write to a shared `sfblob` store, and your folders.** `sfblob get` without `-o DIR` restores what the store holds under your names into your own folders, whoever stored it: another account could once store a startup file (`.bashrc`) that your next `get .` put in place. From 0.12, `get .` puts only your own files in place, a named folder takes another account's ordinary files but never a dot name or a startup folder, and none is made runnable; `sfblob get` also refuses to write a stored `.sfblob` root marker, and the rest goes under `~/<store>-from-<account>/` (LIMITATIONS.md S1 says what is left open).
- **Client-side encryption.** Content is sent to the server as-is. If you need encryption at rest
  from the client's perspective, put [`git-remote-gcrypt`](https://spwhitton.name/tech/code/git-remote-gcrypt/)
  in front of this helper.
- **Traffic analysis.** The server sees which repository is pushed to and when.
- **A compromised terminal or keylogger during `login`.** The password is typed into the process;
  anything that can read it there can read it.
- **A hostile `~/.git-seafile.json` or `accounts.db`.** If an attacker can write those, they can
  already act as you.

### What the log discloses

The log is a set of small files in `log/` **inside the library**, readable by anyone with access to it. An entry lists the refs (branch and tag names with their object ids), the packs (name, size, SHA-256), a random nonce, the writer's clock (`at`) and a note of who wrote it (`by`: the version of this tool and the machine's host name, cut to 200 characters). It carries no account name. Neither `at` nor `by` decides anything, and a later release may change either; `doctor` prints the last writers so that a person can tell which machine wrote lately. It does **not** contain the token or anything derived from it.

### Read-only operations

`repair --dry-run` never writes to the repository. `doctor` writes the **fence** back when a part of it is missing (the marker, the placeholder pack, the ticket folder and the lock file that keep older versions out), and says so; `doctor <url>` also writes two small probe files (a write test and the server's write-once test) and removes them, and says so.

---

## Hardening Checklist

- [ ] Use `https://` for every remote. Treat a plain-HTTP warning as an error to fix.
- [ ] In CI, set `SEAFILE_SERVER` **and** `SEAFILE_TOKEN` together, from the CI secret store.
- [ ] `chmod 600 ~/.git-seafile.json` if you keep a token on disk.
- [ ] Sign in with `git-remote-seafile login` rather than fetching a token with `curl -d`, which
      leaves the password in your shell history.
- [ ] For a self-hosted instance, point `REQUESTS_CA_BUNDLE` at your CA rather than disabling
      verification (which is not possible anyway).
- [ ] Set `NO_PROXY` to include an internal Seafile host when a proxy is configured.
- [ ] Prefer a token scoped to the account you actually need; a Seafile token is not per-library.
- [ ] Run `git-remote-seafile doctor` after changing credentials, to confirm the helper resolves the server and
      token you intended rather than a different tier's.
