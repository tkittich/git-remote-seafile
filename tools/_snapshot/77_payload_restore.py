

# -- Payload restore (see 75_payload.py) -------------------------------------------

# -- restore -------------------------------------------------------------------


def extended_path(path: Path) -> Path:
    """``path`` in Windows' extended-length form, so 260 characters is not a limit.

    Python reaches past MAX_PATH only when the machine opted in
    (``LongPathsEnabled``); the extended-length prefix works everywhere and costs
    nothing elsewhere.  A relative or already-prefixed path is returned unchanged.
    """
    if os.name != "nt":
        return path
    text = str(path)
    bs = chr(92)
    prefix = bs * 2 + "?" + bs
    if text.startswith(prefix) or not os.path.isabs(text):
        return path
    if text.startswith(bs * 2):
        return Path(prefix + "UNC" + bs + text[2:])
    return Path(prefix + text)


def walk_long(root: "Path | str", onerror: "Callable[[OSError], Any] | None" = None) -> Any:
    """``os.walk(root)``, but a directory past 260 characters is entered on every Windows.

    Without ``LongPathsEnabled`` a plain walk treats such a directory as unreadable and
    skips it with no error the caller sees, so a backup left out everything under it
    (AA24).  The walk runs on the extended-length form and the prefix is taken off what
    it yields, so callers keep plain ``dirpath`` values (and still wrap a path in
    ``extended_path`` before a stat, as they did).  Elsewhere it is ``os.walk``.
    """
    if os.name != "nt":
        yield from os.walk(root, onerror=onerror)
        return
    bs = chr(92)
    prefix = bs * 2 + "?" + bs
    long_root = extended_path(Path(os.path.abspath(str(root))))
    for dirpath, dirnames, filenames in os.walk(long_root, onerror=onerror):
        if dirpath.startswith(prefix + "UNC" + bs):
            dirpath = bs + dirpath[len(prefix) + 3:]
        elif dirpath.startswith(prefix):
            dirpath = dirpath[len(prefix):]
        yield dirpath, dirnames, filenames


def _download_aside(client: Any, rid: str, source_path: str, part: Path, size: int) -> bool:
    """Read a copy a retention run set aside (``<sha>.gc-<run>``).  Read only; the caller checks the bytes."""
    folder, _, sha = source_path.rpartition("/")
    for entry in client.list_dir(rid, folder):
        name = str(entry.get("name", ""))
        match = _ASIDE_NAME.match(name)
        if match and match.group(1) == sha:
            if client.download_file_to(rid, f"{folder}/{name}", part, max_bytes=size):
                return True
    return False


def take_back_aside(client: Any, rid: str, base: str, wanted: dict[str, int]) -> set[str]:
    """Rename back the objects of *wanted* (``{sha: size}``) a retention run set aside; those now stored.

    For a push that names them and has nothing under their name: a snapshot not yet pushed when the
    run looked, whose source may since have changed.  Safe beside a retention run, which only ever
    deletes aside names."""
    for sha, size in wanted.items():
        folder = f"{base}/{object_dir(sha)}"
        for entry in client.list_dir(rid, folder):
            match = _ASIDE_NAME.match(str(entry.get("name", "")))
            if match and match.group(1) == sha and entry.get("size") == size:
                if client.rename_entry(rid, f"{folder}/{entry['name']}", sha):
                    break
    held = _remote_objects(client, rid, base, set(wanted))
    return {sha for sha, size in wanted.items() if held.get(sha) == size}


#: Seconds before each attempt after a failed transfer: a dropped link is back within these.
_DOWNLOAD_WAITS = (0.0, 2.0, 10.0, 30.0)


def _download_verified(
    client: Any, rid: str, source_path: str, dest: Path, item: dict[str, Any], scratch: Path
) -> str | None:
    """Fetch one object to ``dest`` via a temporary file; ``None`` on success, else why not.

    The temporary file is under ``.git`` (``scratch``), never beside ``dest``: a
    ``<name>.part`` next to the payload file collided with a real file of that
    name that git had just restored, which was overwritten and then renamed
    away -- and the restore went on to certify the tree.
    """
    part = scratch / f"{item['sha256']}.{os.getpid()}.part"
    last = ""
    verified = False
    failed_transfer = False
    for wait_seconds in _DOWNLOAD_WAITS:
        if failed_transfer:
            time.sleep(wait_seconds)
        failed_transfer = False
        try:
            if not (client.download_file_to(rid, source_path, part, max_bytes=item["size"])
                    or _download_aside(client, rid, source_path, part, item["size"])):
                part.unlink(missing_ok=True)
                return "object not found on the server"
            if part.stat().st_size != item["size"]:
                last = f"size {part.stat().st_size}, manifest says {item['size']}"
                continue
            if _sha256_file(part) != item["sha256"]:
                last = "SHA-256 does not match the manifest"
                continue
            verified = True
            break
        except SnapshotError as exc:
            last = str(exc)
        except Exception as exc:  # transient network or API error: wait, try again
            if getattr(exc, "errno", None) == errno.ENOSPC:
                part.unlink(missing_ok=True)
                raise SnapshotError(f"the disk is full while downloading into {scratch.parent.parent}") from None
            last = f"{type(exc).__name__}: {exc}"
            # A dropped or busy link; a refused token or a missing right answers the same for ever.
            failed_transfer = isinstance(exc, OSError) or re.search(r"HTTP (429|5\d\d)\b", last) is not None
    if verified:
        # Placing the file is not the transfer: a name this volume refuses or a read-only folder fails
        # the same way every time, and trying again re-downloads the whole object (fable-S3-6).
        try:
            os.replace(part, dest)
            return None
        except OSError as exc:
            last = f"could not place the downloaded file: {type(exc).__name__}: {exc}"
    part.unlink(missing_ok=True)
    return last


#: Set in a restored repository once its git part is verified and its payload is still to come;
#: the value is the commit.  The same command then continues instead of refusing a non-empty folder.
_PENDING_MARK = "seafilesnapshot.restorepending"


def _in_restored(into: Path, *args: str) -> "str | None":
    """The output of git in the restored folder, or ``None`` if it failed.  That folder only, never a parent."""
    if not (into / ".git").is_dir():
        return None
    proc = _run(["git", "--git-dir", str(into / ".git"), *args], text=True, encoding="utf-8", errors="replace",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return proc.stdout.strip() if proc.returncode == 0 else None


def pending_restore(into: Path) -> "str | None":
    """The commit an unfinished restore in *into* was restoring, or ``None``."""
    return _in_restored(into, "config", "--local", "--get", _PENDING_MARK) or None


#: What the first run could not restore, kept with the mark so that a continued run does not
#: end by claiming more than the first one would have.
_LEFT_OUT_MARK = "seafilesnapshot.restoreleftout"
#: set beside it when something is not on the disk at all (a link written as its text is)
_NOT_ON_DISK_MARK = "seafilesnapshot.restorenotondisk"


class RestoreRefused(SnapshotError):
    """An unfinished restore that must not be continued: running it again would refuse again."""


def mark_restore_pending(into: Path, rev: str, unholdable: int = 0, as_text: int = 0,
                         names_differ: bool = False) -> None:
    if not (into / PAYLOAD_MANIFEST).is_file():
        return                                      # no large files: nothing to continue
    sha = _in_restored(into, "rev-parse", "--verify", f"{rev}^{{commit}}")
    left_out = [text for count, text in (
        (unholdable, f"{unholdable} file(s) whose names this volume cannot hold"),
        (as_text, f"{as_text} symbolic link(s) written as text files"),
        (names_differ, "name(s) that were not restored as named"),
    ) if count]
    if sha and left_out:
        _in_restored(into, "config", _LEFT_OUT_MARK, "; ".join(left_out))
    if sha and (unholdable or names_differ):
        _in_restored(into, "config", _NOT_ON_DISK_MARK, "true")
    if not sha or _in_restored(into, "config", _PENDING_MARK, sha) is None:
        print("Warning: could not mark this restore as resumable; if it stops while fetching large "
              "files, delete the folder and restore again.", flush=True)
    else:
        print("fetching large files; if this stops, run the same command again to continue.", flush=True)


def clear_restore_pending(into: Path) -> None:
    if not pending_restore(into):
        return
    _in_restored(into, "config", "--unset", _LEFT_OUT_MARK)       # absent unless something was left out
    _in_restored(into, "config", "--unset", _NOT_ON_DISK_MARK)
    if _in_restored(into, "config", "--unset", _PENDING_MARK) is None:
        print(f"Warning: could not clear {_PENDING_MARK} in {into}; running this restore again "
              "would check the large files once more.", flush=True)


def continue_restore(remote: str, into: Path, branch: str, ref: "str | None", branch_explicit: bool,
                     allow_low_disk: bool, verify: bool = False) -> bool:
    """Download what an unfinished restore in *into* still lacks; True when the whole is not restored.

    Deletes and overwrites nothing.
    """
    sha = pending_restore(into) or ""

    def refuse(why: str) -> RestoreRefused:
        return RestoreRefused(f"{into} holds an unfinished restore of {sha[:12]}, but {why}. "
                              "Restore into an empty folder instead.")

    origin = _in_restored(into, "config", "--local", "--get", "remote.origin.url")
    if origin != remote:
        raise refuse(f"it was made from {origin!r}, not from {remote!r}")
    wanted = ref or (branch if branch_explicit else None)
    if wanted and _in_restored(into, "rev-parse", "--verify", f"{wanted}^{{commit}}") != sha:
        raise refuse(f"'{wanted}' is not that commit there")
    if _in_restored(into, "rev-parse", "--verify", "HEAD") != sha:
        raise refuse("another commit has been checked out there since")
    committed = _in_restored(into, "rev-parse", "--verify", f"{sha}:{PAYLOAD_MANIFEST}")
    on_disk = _in_restored(into, "hash-object", "--no-filters", "--", str(into / PAYLOAD_MANIFEST))
    if committed is None or committed != on_disk:
        raise refuse(f"its {PAYLOAD_MANIFEST} is missing or has been changed")
    left_out = _in_restored(into, "config", "--local", "--get", _LEFT_OUT_MARK)
    print(f"continuing the unfinished restore of {sha[:12]} in {into}: only the large files are "
          "fetched.", flush=True)
    if not wanted:
        print("Note: this is the snapshot the first run was restoring, which may not be the newest; for "
              "the newest, restore into an empty folder.", flush=True)
    leftovers = sorted(p.name for p in (into / ".git").glob("grs-restore*") if p.is_dir())
    if leftovers:
        print(f"Note: an earlier run left partial downloads in {into / '.git'} ({', '.join(leftovers[:5])}); "
              "delete them to get the space back, once no other restore is using this folder.", flush=True)
    if verify:
        proc = _run(["git", "-C", str(into), "fsck", "--no-progress", "--no-dangling"], text=True,
                    encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if proc.returncode != 0:
            raise SnapshotError(f"git fsck failed in {into} (rc={proc.returncode})\n{proc.stdout.strip()}")
        print("git fsck: object store intact")
    skipped = restore_payload(remote, into, allow_low_disk=allow_low_disk, rev=sha)
    if skipped or _in_restored(into, "config", "--local", "--get", _NOT_ON_DISK_MARK):          # read before the marks are cleared below
        RUN_FACTS["left_out"] = True
    # The other files were verified by the first run.  What differs from the snapshot now (edited,
    # deleted, or never written) is named, not changed.
    diff = _in_restored(into, "--work-tree", str(into), "-c", "core.quotePath=false",
                        "diff", "--name-status", "--no-renames", sha)
    changed = (diff or "").splitlines()
    if diff is None:
        print("\nWarning: could not compare the other files with the snapshot (git diff failed), so "
              "whether they are all there is not known.", flush=True)
    if changed:
        print(f"\nWarning: {len(changed)} file(s) differ from the snapshot (changed or removed since the "
              "first run, or never written by it); they are left as they are:\n  "
              + "\n  ".join(changed[:10]) + (f"\n  ... and {len(changed) - 10} more" if len(changed) > 10 else ""),
              flush=True)
    clear_restore_pending(into)
    if left_out:
        print(f"\nWarning: the first run could not restore everything: {left_out}.", flush=True)
    whole = not (left_out or changed or diff is None or skipped)
    print(f"restore of {sha[:12]} into {into} is complete" if whole else
          f"restore of {sha[:12]} into {into} is not complete: see the warnings above")
    return bool(left_out or skipped)


def _committed_bytes(repo: Path, rev: str, path: str) -> "bytes | None":
    """The bytes of *path* in *rev*; ``None`` when the snapshot has no such file, an error when git cannot say."""
    listed = _run(["git", "-C", str(repo), "ls-tree", "-z", rev, "--", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    shown = _run(["git", "-C", str(repo), "show", f"{rev}:{path}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) if listed.returncode == 0 and listed.stdout else listed
    if shown.returncode != 0:
        raise SnapshotError(f"could not read {path} of '{rev}' in {repo} (rc={shown.returncode})\n{shown.stderr.decode('utf-8', errors='replace').strip()}")
    return bytes(shown.stdout) if listed.stdout else None


def restore_payload(
    remote: str, into: Path, *, allow_low_disk: bool = False, sample: int | None = None, rev: "str | None" = None
) -> int:
    """Download and verify the payload a restored snapshot's manifest names.

    A security problem in the manifest refuses it whole.  A name this volume cannot
    hold is left out with a ``Warning:``, as a git-stored one is.  An entry that would
    overwrite something already there, or fails to download or verify, is reported --
    the rest is restored -- and the run then fails.  A file already in place that verifies is kept, so
    a rerun into the same directory picks up where it stopped.  With *sample* only
    that many files, chosen at random, are fetched (the restore drill).

    Returns how many files were left out for their names.
    """
    if rev is not None:          # from the commit: a manifest the folder does not show is not a snapshot without large files
        raw = _committed_bytes(into, rev, PAYLOAD_MANIFEST)
    else:
        raw = (into / PAYLOAD_MANIFEST).read_bytes() if (into / PAYLOAD_MANIFEST).is_file() else None
    if raw is None:
        return 0
    try:
        manifest = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise SnapshotError(f"the snapshot's payload manifest is unreadable: {exc}") from None
    files = validate_manifest(manifest, into)
    total_files = len(files)
    if sample is not None and sample < total_files:
        files = random.sample(files, sample)
    problem = restore_space_problem(files, into, allow_low_disk=allow_low_disk)
    if problem is not None:
        raise SnapshotError(problem)
    library, base, server_url = payload_location(remote)
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    of = f" of {total_files}" if len(files) < total_files else ""
    print(f"restoring {len(files)}{of} payload file(s) from {base}/objects ...", flush=True)
    scratch = extended_path(into / ".git" / f"grs-restore-{os.getpid()}")     # one per run
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        return _restore_payload_files(client, rid, base, files, into, scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _claim(owners: dict[tuple[int, int], str], dest: Path, rel: str) -> str | None:
    """Record that *rel* owns the file at *dest*; the path that already owned it, if another did."""
    try:
        info = os.stat(extended_path(dest))
    except OSError:
        return None
    if not info.st_ino:
        return None      # a volume with no file index: nothing to tell two names apart by
    key = (info.st_dev, info.st_ino)
    first = owners.setdefault(key, rel)
    return None if first == rel else first


def _spelled_differently(listings: "dict[Path, set[str]]", dest: Path, rel: str) -> str | None:
    """The name a file already in place goes by, when it is not the manifest's spelling.

    The files git checked out are not in ``owners``, so on a folding volume a manifest name that differs
    from one of them only by case found "its" file already there with the right bytes and was reported
    verified while only the other spelling sat on disk (review c305b0a gemini-S3-5 a).  The directory's own
    listing says which spelling the disk holds; a rerun into the same directory sees the manifest's own.
    """
    names = listings.get(dest.parent)
    if names is None:
        try:
            names = {unicodedata.normalize("NFC", name) for name in os.listdir(dest.parent)}
        except OSError:
            names = set()
        listings[dest.parent] = names
    wanted = unicodedata.normalize("NFC", dest.name)
    if not names or wanted in names:
        return None
    folded = wanted.casefold()
    return next((name for name in sorted(names) if name.casefold() == folded), "another file")


def _restore_payload_files(
    client: Any, rid: str, base: str, files: list[dict[str, Any]], into: Path, scratch: Path
) -> int:
    problems: list[str] = []
    unholdable: list[str] = []
    done = 0
    #: (device, file index) -> the manifest path that owns that file on disk: two entries that
    #: a folding volume maps to one file must not both count as restored (review dfd2269,
    #: gemini-4-hydrogen-2-G1.1: identical bytes made the second one "verified" in silence).
    owners: dict[tuple[int, int], str] = {}
    listings: dict[Path, set[str]] = {}
    # What the volume under *into* refuses, on every platform: a FAT volume mounted on Linux drops a trailing
    # dot (the file then sat under another name and was reported verified) or refuses a colon after the whole
    # object was downloaded (review c305b0a gemini-S3-5 b).  Windows keeps its fixed rules.
    name_problem = destination_name_problem(into)
    total_bytes = sum(item["size"] for item in files)
    fetched = 0
    started = last_pulse = time.monotonic()
    for index, item in enumerate(files, 1):
        rel, sha = item["path"], item["sha256"]
        why = name_problem(rel) if name_problem is not None else None
        if why:
            unholdable.append(f"{rel}: the name {why}")
            continue
        dest = extended_path(into / rel)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            problems.append(f"{rel}: skipped, cannot create its directory ({exc})")
            continue
        if dest.exists() or dest.is_symlink():
            if dest.is_file() and not dest.is_symlink() and _sha256_file(dest) == sha:
                other = _claim(owners, dest, rel) or _spelled_differently(listings, dest, rel)
                if other is not None:
                    problems.append(f"{rel}: skipped, this filesystem treats the name as the same "
                                    f"file as {other}, which was restored first")
                    continue
                done += 1
                continue
            problems.append(f"{rel}: skipped, something else is already there (a name that "
                            "this filesystem treats as the same as another file's)")
            continue
        print(f"downloading [{index}/{len(files)}] {rel} ({human_bytes(item['size'])})", flush=True)
        why = _download_verified(client, rid, f"{base}/{object_dir(sha)}/{sha}", dest, item, scratch)
        if why is not None:
            problems.append(f"{rel}: {why}")
            continue
        try:
            if item.get("mode") == "100755" and os.name != "nt":
                dest.chmod(dest.stat().st_mode | 0o111)
            os.utime(dest, ns=(item["mtime_ns"], item["mtime_ns"]))
        except (OSError, OverflowError, ValueError):
            pass  # content verified; timestamps and mode are best effort
        _claim(owners, dest, rel)
        done += 1
        fetched += item["size"]
        now = time.monotonic()
        if now - last_pulse >= _PULSE_SECONDS:
            last_pulse = now
            print(_progress_line(fetched, total_bytes, now - started, "downloaded"), flush=True)
    if unholdable:
        print(f"\nWarning: {len(unholdable)} payload file(s) have names this volume cannot hold and were not "
              "restored:\n  " + "\n  ".join(unholdable[:20])
              + (f"\n  ... and {len(unholdable) - 20} more" if len(unholdable) > 20 else "")
              + "\nRestore onto a Linux or macOS file system to get them.", flush=True)
    if problems:
        shown = "\n  ".join(problems[:20])
        more = f"\n  ... and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise SnapshotError(
            f"{len(problems)} of {len(files)} payload file(s) were not restored "
            f"({done} were, and verified):\n  {shown}{more}"
        )
    print(f"payload verified: {done} file(s), SHA-256 matches the manifest")
    return len(unholdable)


def portable_name_warning(paths: list[str]) -> str | None:
    """A warning for payload paths a Windows restore would skip, or ``None``."""
    found = [(p, windows_name_problem(p)) for p in paths]
    bad = [(p, why) for p, why in found if why]
    if not bad:
        return None
    shown = "\n".join(f"  {p}: {why}" for p, why in bad[:10])
    more = f"\n  ... and {len(bad) - 10} more" if len(bad) > 10 else ""
    return (
        f"\nWarning: {len(bad)} payload path(s) cannot be restored on Windows under that "
        f"name (a restore there skips and reports them; elsewhere they restore):\n{shown}{more}"
    )
