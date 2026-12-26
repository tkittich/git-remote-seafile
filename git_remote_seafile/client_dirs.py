"""Directories: listing, folder ids, making folders, and what the server does with a name that is taken.

Part of ``SeafileClient`` (``client.py``): this is a mixin of it, moved out without a change to any method.
"""

from __future__ import annotations

from __future__ import annotations
import sys
from typing import Any, TYPE_CHECKING
from urllib.parse import quote
import requests
from .listing import Listing, entries_of
from .client_base import ListedButUnreadableError, MAX_TEXT_FILE_BYTES, NotAFileError, RefusedWrite, SeafileAPIError, SeafileAuthError, SeafileConnectionError, SeafilePermanentError, TransferAborted, UploadCorruptedError, UploadSourceChangedError, WriteRefused, _FAN_OUT, _HEX2, _LAYOUT_DIR_NAMES, _LINK_IN_ERROR, _STORE_LAYOUT, _denied_hint, _inside_scope, _is_layout_dir, _is_seafile_copy_of, _link_authority_is_sane, _refuse_write, _scrub_transfer_error, _transfer_authority  # noqa: F401

from .client_host import ClientHost

if TYPE_CHECKING:
    from types import ModuleType

def _client() -> "ModuleType":
    """The ``client`` module, looked up when needed: it imports this one, and tests patch names on it."""
    from . import client

    return client

def refuse_a_file_in_the_way(held: "list[dict[str, Any]]", base: str, names: "list[str]") -> None:
    """mkdir onto a file's name answers success and makes "<name> (1)" (measured, CE and Pro 13.0.29): under refs/ that empty folder stopped every later listing."""
    files = {str(e.get("name")) for e in held if e.get("type") == "file"}
    for name in names:
        if name in files:
            raise RefusedWrite(f"cannot create the folder {base.rstrip('/')}/{name}: a file has that name (a branch 'a' and a branch 'a/b' cannot both exist)")


class _DirectoryMixin(ClientHost):
    """Directories: listing, folder ids, making folders, and what the server does with a name that is taken."""

    def list_dir(self, repo_id: str, path: str = "/", *, fresh: bool = False) -> list[dict[str, Any]]:
        """List entries in a directory; empty when it is empty or its parent does not list it either (:func:`listing.entries_of`).

        With *fresh* the request carries a one-off ``&_=<nonce>`` and ``Cache-Control: no-cache``: Seafile ignores the unknown
        parameter, and a cache keyed on the URL then cannot answer it from before a write (measured behind a caching proxy,
        PROTOCOL.md section 10).  It is a courtesy and not a proof: a cache that ignores the nonce is caught by comparing the
        listing's ``oid`` header with the id the parent's entry gave.
        """
        return entries_of(self, repo_id, path, fresh=fresh)

    def list_dir_checked(self, repo_id: str, path: str = "/", *, fresh: bool = False) -> "list[dict[str, Any]] | None":
        """As ``list_dir``, but ``None`` when the directory does not exist: a missing folder and an empty one are different answers
        for a caller that decides from them (``gc`` reading ``pins/``: a vanished pin folder must stop it, round 9, Opus P4)."""
        listing = self.list_dir_listing(repo_id, path, fresh=fresh)
        return None if listing is None else list(listing.entries)

    def list_dir_listing(self, repo_id: str, path: str = "/", *, fresh: bool = False) -> "Listing | None":
        """The entries of a directory **with the folder's own id** (the ``oid`` response header), or ``None`` when it does not exist."""
        clean_path = ("/" + path.strip("/")).rstrip("/") or "/"
        resp = self._ask_now(f"{self.server_url}/api2/repos/{repo_id}/dir/?p={quote(clean_path, safe='/')}")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise SeafileAPIError(
                f"Failed to list dir {clean_path}: HTTP {resp.status_code} {self._said(resp.text)}"
                + _denied_hint(resp, "see"),
                http_status=resp.status_code,
            )
        data = self._json_body(resp, f"the listing of {clean_path}")
        # Normalise here, once, so no caller has to guard: a non-array response
        # is a protocol error worth naming rather than an AttributeError three
        # frames later, and a non-object element cannot be a directory entry.
        if not isinstance(data, list):
            raise SeafileAPIError(
                f"Failed to list dir {clean_path}: expected a JSON array, got {type(data).__name__}"
            )
        # An entry without a string name cannot be addressed or compared, and
        # every caller indexes ``name``; drop it here once instead of crashing
        # in a caller with a bare KeyError.
        oid = resp.headers.get("oid") if isinstance(getattr(resp, "headers", None), (dict, requests.structures.CaseInsensitiveDict)) else None
        return Listing(
            clean_path,
            tuple(e for e in data if isinstance(e, dict) and isinstance(e.get("name"), str)),
            oid if isinstance(oid, str) and oid else None,
        )

    def dir_exists(self, repo_id: str, dir_path: str) -> bool:
        """Check if directory exists on Seafile."""
        clean_path = ("/" + dir_path.strip("/")).rstrip("/") or "/"
        if clean_path == "/":
            return True
        if (repo_id, clean_path) in self._known_dirs:
            return True
        resp = self._ask_now(f"{self.server_url}/api2/repos/{repo_id}/dir/?p={quote(clean_path, safe='/')}")
        if resp.status_code == 200:
            self._known_dirs.add((repo_id, clean_path))
            return True
        if resp.status_code == 404:
            return False
        # Anything else is "cannot tell", and answering "cannot tell" as "does
        # not exist" is how a transient 5xx becomes a duplicate mkdir or a
        # skipped path.  list_dir() beside this raises for exactly these states,
        # so the two now agree: 200 is yes, 404 is no, anything else is an error
        # the caller can decide about.
        raise SeafileAPIError(
            f"Failed to check dir {clean_path}: HTTP {resp.status_code} {self._said(resp.text)}"
            + _denied_hint(resp, "see"),
            http_status=resp.status_code,
        )

    def refuse_folder(self, repo_id: str, path: str) -> None:
        """Raise unless the server says *path* is not a folder.

        An upload with ``replace=1`` onto a folder replaces it, and everything in it, with the
        file (haiwen/seafile#3130; measured, CE and Pro 13.0.29).  Asked afresh, about the path
        itself: Pro answers 403 for a folder this account may not see, which a listing of the
        parent leaves out.  Only a 404 allows the write.  The folder can still appear after this.
        """
        clean_path = "/" + path.strip("/")
        url = f"{self.server_url}/api2/repos/{repo_id}/dir/?p={quote(clean_path, safe='/')}"
        resp = self._ask_now(url)
        if resp.status_code == 404:
            return
        if resp.status_code == 200:
            raise RefusedWrite(
                f"{clean_path} is a folder on the server, and writing a file there would delete "
                "everything in it. A branch or tag cannot have the name of a folder that holds "
                "others ('a' beside 'a/b'); if the folder is empty, delete it in the web UI"
            )
        raise RefusedWrite(
            f"cannot tell whether {clean_path} is a folder (HTTP {resp.status_code} "
            f"{self._said(resp.text)}), so nothing was written" + _denied_hint(resp, "see"),
            http_status=resp.status_code,
        )

    def evict_known_dir(self, repo_id: str, dir_path: str) -> None:
        """Forget a cached directory (the caller deleted it on the server)."""
        clean_path = ("/" + dir_path.strip("/")).rstrip("/")
        self._known_dirs.discard((repo_id, clean_path))

    def _drop_mkdir_copies(self, repo_id: str, parent: str, part: str, copies: "list[str]", listed_before: bool) -> None:
        """Deal with the numbered copies a mkdir of ``<parent>/<part>`` made: remove an empty copy of one of the helper's own folders, name anything else."""
        current = f"{parent.rstrip('/')}/{part}"
        for copy in copies:
            copy_path = f"{parent.rstrip('/')}/{copy}"
            if not listed_before:
                # The listing before the mkdir failed, so whether this copy is
                # new cannot be told: never removed, but no longer unmentioned
                # either (review 06cc623, opus G3.1).
                sys.stderr.write(
                    f"Warning: {copy_path} is beside {current}; it may be a numbered "
                    "copy two clients made by creating the folder at once, or a "
                    "folder that was there before. Nothing uses it; check it in the "
                    "web UI\n"
                )
                sys.stderr.flush()
                continue
            if not _is_layout_dir(parent, part, self.layout_root, self.store_layout):
                sys.stderr.write(
                    f"Warning: {copy_path} appeared beside {current} as it was created "
                    "(Seafile makes a numbered copy when two clients create a folder at "
                    "once); nothing uses it. It is not one of the helper's own folders, "
                    "so it is left for you to delete in the web UI\n"
                )
                sys.stderr.flush()
                continue
            try:
                if self.hidden_history_risk(repo_id, noun="folders"):  # type: ignore[attr-defined]
                    # An account that is not the owner of a Professional library sees an empty list for a folder that holds what it cannot see,
                    # and a folder delete removes that too (W15): the copy is left, and `doctor` can say it.
                    sys.stderr.write(f"Warning: {copy_path} is a numbered copy of a folder made as two clients created it at once; nothing uses it. "
                                     "This account is not the library's owner, so it is left for the owner to delete\n")
                    sys.stderr.flush()
                    continue
                removed = self.list_dir(repo_id, copy_path, fresh=True) == []
                if removed:
                    self.delete_entry(repo_id, copy_path)
            except (SeafileAPIError, requests.RequestException):
                removed = False
            if not removed:
                # The other client of the pair saw the same copy and may have
                # removed it first: gone is what was wanted, not a warning.
                try:
                    removed = not self.dir_exists(repo_id, copy_path)
                except (SeafileAPIError, requests.RequestException):
                    removed = False
            if not removed:
                sys.stderr.write(
                    f"Warning: {copy_path} was created beside {current} by two clients "
                    "creating it at once and could not be removed; nothing uses it, "
                    "and it can be deleted in the web UI\n"
                )
                sys.stderr.flush()

    def mkdir_many(self, repo_id: str, parent: str, names: "list[str]") -> None:
        """Make sure the folders *names* exist in *parent*, with **one** listing of the parent before and one after, not two and an existence check a folder (a batched put makes up to 256).  The guard
        against Seafile's create-or-duplicate mkdir is that of :meth:`mkdir_p`; a folder whose create did not report success goes through :meth:`mkdir_p`."""
        base = ("/" + parent.strip("/")).rstrip("/")
        wanted = [n for n in dict.fromkeys(names) if (repo_id, f"{base}/{n}") not in self._known_dirs]
        if not wanted:
            return
        self.mkdir_p(repo_id, base or "/")
        held = self.list_dir(repo_id, base or "/", fresh=True)
        refuse_a_file_in_the_way(held, base, wanted)          # a file of the name is not the folder
        before = {str(e.get("name")) for e in held}
        missing = [n for n in wanted if n not in before]
        for name in wanted:
            if name in before:
                self._known_dirs.add((repo_id, f"{base}/{name}"))

        def create(name: str) -> int:
            url = f"{self.server_url}/api2/repos/{repo_id}/dir/?p={quote(f'{base}/{name}', safe='/')}"
            return self._send_waiting_out_a_throttle(lambda: self.session.post(url, data={"operation": "mkdir"}, timeout=self.timeout)).status_code

        # a few at a time, the count found at run time (probed on CE and Pro: distinct names under one parent make no copies; BACKLOG 11l)
        try:
            codes = _client()._server_writes(missing, create)
            for name, code in zip(missing, codes, strict=True):
                if code in (200, 201):
                    self._known_dirs.add((repo_id, f"{base}/{name}"))
            for name, code in zip(missing, codes, strict=True):
                if code not in (200, 201):
                    self.mkdir_p(repo_id, f"{base}/{name}")
        finally:
            # also after a create that raised or answered nothing usable: it may have landed, as a numbered copy (round 32, Gemini 1.5)
            if missing:
                self._drop_copies_of_new_folders(repo_id, base or "/", missing, before, wanted)

    def _drop_copies_of_new_folders(self, repo_id: str, parent: str, names: "list[str]", before: "set[str]", wanted: "list[str]") -> None:
        try:
            after = [str(e.get("name")) for e in self.list_dir(repo_id, parent, fresh=True) if e.get("type") == "dir" and str(e.get("name")) not in before]
        except (SeafileAPIError, requests.RequestException):
            return
        for name in names:
            copies = [c for c in after if c not in wanted and _is_seafile_copy_of(name, c)]
            if copies:
                self._drop_mkdir_copies(repo_id, parent, name, copies, True)

    def mkdir_p(self, repo_id: str, dir_path: str) -> None:
        """Recursively ensure a directory path exists without duplicate creation."""
        clean_dir = ("/" + dir_path.strip("/")).rstrip("/")
        if not clean_dir or clean_dir == "/":
            return

        parts = [p for p in clean_dir.strip("/").split("/") if p]
        current = ""
        for part in parts:
            current = f"{current}/{part}"
            if (repo_id, current) in self._known_dirs:
                continue
            if self.dir_exists(repo_id, current):
                self._known_dirs.add((repo_id, current))
                continue

            # What the parent held before: a `<name> (N)` folder already there is not a
            # copy this mkdir made -- a person's own, or another repository named that
            # way mid first push -- and was deleted as one (review 4f1cdd4: opus-5.5,
            # deepseek-v4.1-flash and glm-5.3 G2.1).  A listing that fails leaves the
            # set unknown, and then nothing is removed.
            parent = current.rpartition("/")[0] or "/"
            try:
                held = self.list_dir(repo_id, parent)
                before: set[str] | None = {str(e.get("name")) for e in held}
            except (SeafileAPIError, requests.RequestException):
                held, before = [], None
            refuse_a_file_in_the_way(held, current.rpartition("/")[0], [part])
            url = f"{self.server_url}/api2/repos/{repo_id}/dir/?p={quote(current, safe='/')}"
            # A 429 refuses before acting, so it is waited out and the create sent again; a
            # timeout may have landed and is not (AA23: the AA18 listing run died here).
            def _create(u: str = url) -> requests.Response:
                return self.session.post(u, data={"operation": "mkdir"}, timeout=self.timeout)

            resp = self._send_waiting_out_a_throttle(_create)
            if resp.status_code in (200, 201):
                # Seafile's mkdir is create-or-duplicate: on a name a concurrent
                # client just took it answers success and creates a copy beside
                # it (measured on CE 13.0.28: six simultaneous creates made three
                # directories, no errors).  The copy is named before the last
                # extension, "<stem> (1)<ext>": two first pushes at once on Pro
                # 13.0.29 left ".git-lock (1).d" beside ".git-lock.d".  Nothing
                # ever addresses the copy -- every later request names `current`
                # by path, so both clients use the one directory (the same run:
                # each waited on the other's lock ticket) -- and the copy is
                # only litter.  An empty copy of one of the helper's own layout
                # folders is removed; a copy of a folder a person named, or one
                # that holds anything, is not ours to judge and is named instead.  One listing per
                # *created* directory (two, with the one before), so an established
                # repository pays nothing.
                try:
                    copies = [
                        str(e.get("name")) for e in self.list_dir(repo_id, parent)
                        if e.get("type") == "dir" and str(e.get("name")) not in (before or ())
                        and _is_seafile_copy_of(part, str(e.get("name")))
                    ]
                except (SeafileAPIError, requests.RequestException):
                    copies = []
                self._drop_mkdir_copies(repo_id, parent, part, copies, before is not None)
                self._known_dirs.add((repo_id, current))
                continue
            if resp.status_code == 400 and "already exists" in resp.text.lower():
                self._known_dirs.add((repo_id, current))
                continue

            # The mkdir did not report success.  Before giving up, check whether
            # the directory is there anyway -- it may have been created
            # concurrently, or the server may answer with an unexpected status.
            # Note that list_dir returns [] (never None) for a missing
            # directory, so testing a listing for emptiness silently reports
            # success for a directory that was never created, and caches it as
            # known so it is never retried.
            if self.dir_exists(repo_id, current):
                self._known_dirs.add((repo_id, current))
                continue

            raise SeafileAPIError(
                f"Failed to create directory {current}: HTTP {resp.status_code} {self._said(resp.text)}"
                + _denied_hint(resp, "write"), http_status=resp.status_code,
            )
