

# -- Payload views -------------------------------------------------------------
#
# A snapshot's payload is stored by hash, which is right for the store and useless
# to a person who wants to look.  A *view* is a directory of real file names built
# on the server by copying and renaming objects: no data moves (a server-side copy
# shares blocks; measured at 20-30 ms for 1,500 entries and 0 bytes on disk), and
# it is a convenience that can be deleted and rebuilt at any time -- the objects
# and the manifest stay the source of truth.
#
# Views are *not* byte-faithful restores: they carry no mode and no mtime, and the
# server's name rules apply (NFC, a double quote becomes %22, 255 bytes), so a file
# whose name cannot be held is reported and left out.  `--restore` is the faithful
# path.

_VIEW_NAME_BYTES = 255

#: A finished view <repo>-view/<name> has a small file <repo>-view/<name>.grs-view beside it, written
#: LAST and naming the vault.  It is the proof for the one delete this tool makes in a view
#: (--payload-view-replace): a folder without it is not known to be a finished view of this vault
#: (another tool's folder, a build that stopped half way) and is never deleted.
_VIEW_MARKER_SUFFIX = ".grs-view"


def _view_marker_text(repo_path: str, snapshot: Any, dir_id: str) -> bytes:
    return (json.dumps({"vault": repo_path, "snapshot": snapshot, "dir_id": dir_id,
                        "tool": "git-seafile-snapshot"}, sort_keys=True) + "\n").encode("utf-8")


def _view_marker(client: Any, rid: str, marker: str) -> "dict[str, Any] | None":
    """The marker file's content as a dict: ``None`` when there is no marker, ``{}`` when it is unreadable."""
    from git_remote_seafile.client import read_listed_text

    text = _api(lambda: read_listed_text(client, rid, marker), f"reading {marker}")
    if not text:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _view_dir_id(client: Any, rid: str, root: str) -> "str | None":
    """The server's id of the folder *root* (a hash of everything in it), from its parent's listing."""
    parent, _sep, leaf = root.rpartition("/")
    for entry in _api(lambda: client.list_dir(rid, parent), f"listing {parent}") or []:
        if entry.get("name") == leaf and entry.get("type") == "dir":
            ident = entry.get("id")
            return ident if isinstance(ident, str) and ident else None
    return None


def add_payload_view_arguments(parser: Any) -> None:
    parser.add_argument(
        "--payload-view",
        nargs="?",
        const="snapshot",
        default=None,
        metavar="REF",
        help="build a browsable directory of real file names for a snapshot of --remote "
        "(a branch name, or one like snapshot~2; default: the 'snapshot' branch), beside "
        "the vault as <path>-view/<name>, by server-side copy of the stored objects. "
        "No data is transferred; it is a convenience view, not a restore",
    )
    parser.add_argument(
        "--payload-view-name",
        default=None,
        metavar="NAME",
        help="with --payload-view: the directory name under <path>-view (default: the "
        "snapshot id, which is stable for identical content)",
    )
    parser.add_argument(
        "--payload-view-replace",
        action="store_true",
        help="with --payload-view: delete an existing view of that name first, so "
        "'current' can be rebuilt in place. Only a finished view of this vault is deleted "
        "(it has a <name>.grs-view marker beside it); anything else is left and reported",
    )


def payload_view_conflicts(args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    if args.payload_view is not None:
        for flag, value in (("--restore", args.restore), ("--maintain", args.maintain),
                            ("--dry-run", args.dry_run), ("--payload-gc", args.payload_gc),
                            ("--payload-verify", args.payload_verify),
                            ("--payload-min-size", args.payload_min_size),
                            ("--payload-auto-ratio", args.payload_auto_ratio is not None),
                            ("--no-payload", args.no_payload)):
            if value:
                problems.append(f"{flag} does not apply to --payload-view")
        if not args.remote:
            problems.append("--payload-view requires --remote <url>")
        name = args.payload_view_name
        if name is not None and (
            not name or "/" in name or "\\" in name or name in (".", "..")
            # A server strips edge spaces and trailing dots from a name, so such a name could address a
            # different folder than the one checked; a control character is no name at all; the
            # marker's own suffix would let a view's name collide with another view's marker.
            or name != name.strip(" ") or name.endswith(".") or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            or name.endswith(_VIEW_MARKER_SUFFIX) or name == ".git-lock.d"
            # the marker <name>.grs-view must itself be a nameable file
            or len(name.encode("utf-8")) > _VIEW_NAME_BYTES - len(_VIEW_MARKER_SUFFIX)
        ):
            problems.append("--payload-view-name must be a plain directory name")
    else:
        if args.payload_view_name is not None:
            problems.append("--payload-view-name only applies to --payload-view")
        if args.payload_view_replace:
            problems.append("--payload-view-replace only applies to --payload-view")
    return problems


def _manifest_at(remote: str, ref: str) -> dict[str, Any]:
    """The manifest of snapshot *ref* (``branch`` plus an optional ``~N``/``^``)."""
    cut = min((i for i, ch in enumerate(ref) if ch in "~^@:"), default=len(ref))
    branch, suffix = ref[:cut] or "snapshot", ref[cut:]
    with tempfile.TemporaryDirectory(prefix="grs-payload-view-") as td:
        repo = _scratch_history_repo(td)
        git(
            repo, None,
            ["fetch", "-q", "--no-tags", remote, "+refs/heads/*:refs/remotes/remote/*"],
            cwd=Path(td), status=f"fetching the history of {remote}", stall_limit=None,
        )
        rev = git(
            repo, None,
            ["rev-parse", "--verify", f"refs/remotes/remote/{branch}{suffix}^{{commit}}"],
            cwd=Path(td), check=False,
        )
        if rev.returncode != 0:
            raise SnapshotError(f"cannot resolve {ref!r} in the history of {remote}")
        body = git(
            repo, None, ["show", f"{rev.stdout.strip()}:{PAYLOAD_MANIFEST}"],
            cwd=Path(td), check=False,
        )
        if body.returncode != 0:
            raise SnapshotError(f"{ref!r} is a snapshot with no payload manifest; nothing to view")
        try:
            data = json.loads(body.stdout)
        except (ValueError, RecursionError):
            raise SnapshotError(f"the payload manifest of {ref!r} is unreadable") from None
    check_manifest_shape(data, f"the payload manifest of {ref!r}")
    return data


def _view_name(rel: str) -> str:
    """The name the server will hold for a source path (NFC, quote escaped)."""
    return "/".join(
        unicodedata.normalize("NFC", part).replace('"', "%22") for part in rel.split("/")
    )


def _place_object(client: Any, rid: str, source_dir: str, sha: str, target: str, name: str) -> None:
    """Copy one object into *target* (it keeps its hash name) and rename it."""
    if not client.copy_entries(rid, source_dir, [sha], target):
        raise SnapshotError(f"the server refused to copy object {sha[:12]} into {target}")
    # A file named by its own hash (a content-addressed store) is already in place:
    # renaming it onto its own name made Seafile number it "<sha> (1)" (review
    # 06cc623, gemini G3.1b).
    if name == sha:
        return
    if not client.rename_entry(rid, f"{target}/{sha}", name):
        raise SnapshotError(f"the server would not rename an object to {name!r}")


def hash_name_clashes(made: "list[tuple[str, str, str]]") -> "list[tuple[str, str, str]]":
    """Entries named with the hash of ANOTHER object placed in the same folder.

    A copy lands under its object's hash and is then renamed, so such a name is taken by the first
    copy and the other object's rename would move the wrong file.  (An entry named by its own hash is
    handled by :func:`view_order`.)
    """
    shas_in: dict[str, set[str]] = {}
    for directory, _name, sha in made:
        shas_in.setdefault(directory, set()).add(sha)
    return [(d, n, s) for d, n, s in made if n != s and n in shas_in[d]]


def view_order(made: "list[tuple[str, str, str]]") -> "list[tuple[str, str, str]]":
    """The order a view is built in: within a folder, a file named by its own hash goes last.

    A server-side copy lands under the object's hash and is then renamed.  The file named by its own hash
    needs no rename, so if it were placed first, the copy for a same-bytes file after it would find the name
    taken, be numbered ``<sha> (1)``, and the rename would move the first file instead (review c305b0a
    fable-S3-2).  Placed last, its name is free when the others are done.
    """
    return sorted(made, key=lambda entry: (entry[0], entry[1] == entry[2], entry[1], entry[2]))


def _replace_and_build(
    client: Any, rid: str, library: str, base: str, repo_path: str, root: str, view_name: str,
    manifest: dict[str, Any], files: list[dict[str, Any]], replace: bool, lock: Any,
) -> int:
    """Check, replace and build one view.  The caller holds the view lock: two runs of one view
    name used to interleave their deletes and copies and mark the mixed result finished.  The lease
    is renewed while copies are placed and proven again before each step that deletes or marks."""

    def hold(step: str) -> None:
        if not lock.verify_ownership(fresh=True):
            raise SnapshotError(
                f"the view lock was lost before {step}, so another run may be working on this "
                "vault's views; nothing more was changed. Wait for it, then run this again"
            )

    marker = f"{root}{_VIEW_MARKER_SUFFIX}"
    marker_data = _view_marker(client, rid, marker)
    if not _api(lambda: client.dir_exists(rid, root), f"checking {root}"):
        if marker_data is not None:
            # A marker with no folder: a view deleted by hand, or a replace that stopped between its
            # two deletes.  It describes nothing, and left in place it would make the half-built view
            # about to be made look finished.  Removed only if it names this vault.
            if marker_data.get("vault") != repo_path:
                raise SnapshotError(
                    f"{marker} exists and "
                    + (f"names another vault ({marker_data.get('vault')!r}); " if marker_data else "cannot be read; ")
                    + "nothing was changed. Pick another --payload-view-name"
                )
            hold("removing a stale marker")
            if not _api(lambda: client.delete_entry(rid, marker), f"removing {marker}"):
                raise SnapshotError(f"the server would not remove the stale {marker}; delete it by hand and retry")
    else:
        # The proof is two things together: the marker names this vault, AND the folder is exactly
        # the one the marker was written for (its listed directory id, a hash of everything in it,
        # was recorded when the build finished).  A folder a person emptied and refilled, renamed
        # into place or made themselves under a leftover marker has another id and is never deleted.
        have = _view_dir_id(client, rid, root)
        recorded = marker_data or {}
        ours = recorded.get("vault") == repo_path and bool(recorded.get("dir_id")) \
            and recorded.get("dir_id") == have
        if not replace:
            raise SnapshotError(
                f"{root} already exists; pick another --payload-view-name"
                + (" or pass --payload-view-replace" if ours else
                   " (it is not a finished view of this vault, so --payload-view-replace would "
                   "not remove it: delete it by hand if it is yours)")
            )
        if not ours:
            raise SnapshotError(
                f"{root} exists but is not a finished view of this vault (no {marker} naming "
                f"{repo_path}): a view that stopped half way, one made by an older version, or a "
                "folder that is not a view at all. Nothing was deleted; delete it by hand if it "
                "is yours, or pick another --payload-view-name"
            )
        # The marker goes first: a folder left without one fails safe (never deleted again), whereas a
        # marker left without its folder could make a half-built replacement look finished.
        hold("replacing the old view")
        if not _api(lambda: client.delete_entry(rid, marker), f"removing {marker}"):
            raise SnapshotError(f"the server would not remove {marker}; nothing was deleted")
        # Read the folder's id again, just before the delete: a file added since the first read
        # (web page, sync client) changes it, and then the folder stays (without a marker: never
        # deleted again) rather than losing that file.
        hold("deleting the old view")
        if _view_dir_id(client, rid, root) != have:
            raise SnapshotError(
                f"{root} changed while it was being replaced; it was left as it is. Delete it by hand "
                "if you no longer need it"
            )
        if not _api(lambda: client.delete_entry(rid, root), f"removing the old {root}"):
            # delete_entry answers False for a refusal the server reports as a
            # status, and _api only converts exceptions: swallowing that built
            # the new view into the old one's remains.
            raise SnapshotError(
                f"the server would not remove the old view {root}; delete it by hand or "
                "pick another --payload-view-name"
            )

    skipped: list[str] = []
    seen: set[str] = set()
    made: list[tuple[str, str, str]] = []   # (directory, shown name, sha)
    for item in files:
        shown = _view_name(item["path"])
        parts = shown.split("/")
        if any(len(part.encode("utf-8")) > _VIEW_NAME_BYTES for part in parts):
            skipped.append(f"{item['path']}: a name over {_VIEW_NAME_BYTES} bytes cannot be held")
            continue
        if shown in seen:
            skipped.append(f"{item['path']}: becomes the same name as another file")
            continue
        seen.add(shown)
        made.append(("/".join(parts[:-1]), parts[-1], item["sha256"]))

    # A copy lands under its object's hash and is then renamed.  A file named with the hash of ANOTHER
    # object placed in the same folder would take that name first, and the other object's rename would
    # move this file instead (the wrong bytes under a right-looking name).  Such a file is reported
    # and left out, as one the server cannot name is.
    clashing = hash_name_clashes(made)
    for d, n, _s in clashing:
        skipped.append(f"{d + '/' if d else ''}{n}: its name is the hash of another object in the same folder")
    made = [entry for entry in made if entry not in clashing]

    # A server-side copy adds no blocks, but the library's quota counts each copy
    # at its full size (measured, SNAPSHOT.md 15.1, and again on a real server:
    # a view of one 70 MiB object grew the library by 70.0 MiB): a view of a
    # large snapshot can use what the next backup needs.  Said before anything
    # is built, and again in the closing line.
    sizes = {item["sha256"]: item["size"] for item in files}
    counted = sum(sizes[sha] for _d, _n, sha in made)
    payload_preflight(client, rid, counted, action="copies (counted at full size)")
    print(f"building {root}: {len(made)} file(s) ...", flush=True)
    try:
        _api(lambda: client.mkdir_p(rid, root), f"creating {root}")
        done_dirs: set[str] = set()
        for index, (directory, shown_name, sha) in enumerate(view_order(made), 1):
            lock.maybe_renew(20.0)
            target = root + ("/" + directory if directory else "")
            if target not in done_dirs:
                _api(lambda t=target: client.mkdir_p(rid, t), f"creating {target}")
                done_dirs.add(target)
            source_dir = f"{base}/{object_dir(sha)}"
            _api(
                lambda s=source_dir, h=sha, t=target, n=shown_name:
                _place_object(client, rid, s, h, t, n),
                f"placing {shown_name}",
            )
            if index % 100 == 0 or index == len(made):
                print(f"built [{index}/{len(made)}]", flush=True)
        # Last: only a view that was built to the end carries the marker, and the marker records the
        # folder's directory id as it stands now.
        hold("marking the view finished")
        built_id = _view_dir_id(client, rid, root)
        if not built_id:
            raise SnapshotError(f"the server did not list {root} with an id, so it cannot be marked")
        if not _api(
            lambda: client.upload_file(rid, f"{repo_path}-view", f"{view_name}{_VIEW_MARKER_SUFFIX}",
                                       _view_marker_text(repo_path, manifest.get("snapshot"), built_id),
                                       replace=True),
            f"writing {marker}",
        ):
            raise SnapshotError(f"the server would not take {marker}")
    except SnapshotError as ex:
        raise SnapshotError(
            f"{ex}\nThe view {root} may be unfinished: do not rely on it. "
            "--payload-view-replace only removes a view that was marked finished; delete this one "
            "by hand, then run this again."
        ) from None
    print(
        f"view ready: {library}:{root} ({len(made)} file(s), {human_bytes(counted)}; the server "
        "copied them without moving data, but the library's quota and size now count each "
        f"copy at its full size -- delete the view and its {view_name}{_VIEW_MARKER_SUFFIX} file when "
        "you are done with it)"
    )
    if skipped:
        shown = "\n  ".join(skipped[:20])
        more = f"\n  ... and {len(skipped) - 20} more" if len(skipped) > 20 else ""
        print(f"Warning: {len(skipped)} file(s) were left out of the view:\n  {shown}{more}")
    return 0


def payload_view(
    remote: str, ref: str, *, name: str | None, replace: bool, vault: Path | None = None
) -> int:
    manifest = _manifest_at(remote, ref)
    files = validate_manifest(manifest, Path(tempfile.gettempdir()) / "grs-view-validate")
    library, base, server_url = payload_location(remote)
    repo_path = base[: -len("/payload")]
    client = _api(lambda: _open_client(server_url), "opening the Seafile client")
    rid = _api(lambda: client.get_repo_id(library), f"finding library {library!r}")
    view_name = name or manifest.get("snapshot")
    if view_name:
        # the server holds names in NFC; a decomposed spelling would never match its listing
        view_name = unicodedata.normalize("NFC", view_name)
    if not view_name:
        raise SnapshotError("the manifest names no snapshot id; give the view a name")
    root = f"{repo_path}-view/{view_name}"

    held = _remote_objects(client, rid, base, {item["sha256"] for item in files})
    absent = [item["path"] for item in files if held.get(item["sha256"]) != item["size"]]
    if absent:
        raise SnapshotError(
            f"{len(absent)} object(s) of this snapshot are missing from the server (first: "
            f"{absent[0]}); a view of it would be incomplete"
        )
    from git_remote_seafile.lock import RemoteLock, RepositoryLockedError

    # One lock for the vault's views: a view is checked, deleted, built and marked as one step.
    # Without it two scheduled refreshes of one name mixed their copies and marked the result finished.
    lock = RemoteLock(client, rid, f"{repo_path}-view")
    try:
        lock.acquire()
    except RepositoryLockedError as ex:
        raise SnapshotError(
            f"another run is building a view of this vault ({ex}); wait for it, then run this again. If no run "
            f"is, its lock is at seafile://{server_url.rstrip('/') + '/' if server_url else ''}{library}/{repo_path.strip('/')}-view"
        ) from None
    except Exception as ex:
        raise SnapshotError(f"the lock for this vault's views could not be taken: {ex}") from None
    try:
        return _replace_and_build(
            client, rid, library, base, repo_path, root, view_name, manifest, files, replace, lock
        )
    finally:
        lock.release()


def payload_command(args: argparse.Namespace) -> int | None:
    """Run a payload sub-command (verify, view, retention); ``None`` for a snapshot run."""
    vault = expand_path(args.vault) if args.vault else None
    if args.payload_verify is not None:
        return payload_verify(
            args.remote, vault, count=args.payload_verify, allow_low_disk=args.allow_low_disk
        )
    if args.payload_view is not None:
        return payload_view(
            args.remote, args.payload_view, name=args.payload_view_name,
            replace=args.payload_view_replace, vault=vault,
        )
    if args.payload_gc:
        return payload_gc(
            args.remote, vault, delete=args.payload_delete,
            grace_days=args.payload_grace_days, keep=args.payload_keep,
            accept_loss=args.payload_accept_loss, accepted=args.payload_accept_rewrite,
            allow_low_disk=args.allow_low_disk,
            allow_non_owner=args.payload_allow_non_owner,
        )
    return None
