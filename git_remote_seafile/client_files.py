"""Operations on files and libraries: rename, copy, move, delete, zip downloads, history limits.

Part of ``SeafileClient`` (``client.py``): this is a mixin of it, moved out without a change to any method.
"""

from __future__ import annotations

import sys
import time
from typing import Any, Callable, TYPE_CHECKING
from urllib.parse import quote, unquote, urlparse
import requests
from .client_base import ListedButUnreadableError, MAX_TEXT_FILE_BYTES, NotAFileError, RefusedWrite, SeafileAPIError, SeafileAuthError, SeafileConnectionError, SeafilePermanentError, TransferAborted, UploadCorruptedError, UploadSourceChangedError, WriteRefused, _FAN_OUT, _HEX2, _LAYOUT_DIR_NAMES, _LINK_IN_ERROR, _STORE_LAYOUT, _denied_hint, _inside_scope, _is_layout_dir, _is_seafile_copy_of, _link_authority_is_sane, _refuse_write, _scrub_transfer_error, _transfer_authority  # noqa: F401

from . import still
from .client_host import ClientHost

if TYPE_CHECKING:
    from types import ModuleType

def _client() -> "ModuleType":
    """The ``client`` module, looked up when needed: it imports this one, and tests patch names on it."""
    from . import client

    return client

#: names one server-side copy or move takes
_ENTRIES_A_REQUEST = 100


#: one note a process about leftovers that stay (``remove_leftover``)
_LEFTOVER_SAID = False


def _every_batch(send: "Callable[[list[str]], None]", names: "list[str]") -> None:
    """*send* each request's worth of *names*; every one is tried (a caller that lists afterwards counts what did arrive), then the first refusal is raised."""
    first: "SeafileAPIError | None" = None
    for i in range(0, len(names), _ENTRIES_A_REQUEST):
        try:
            send(names[i:i + _ENTRIES_A_REQUEST])
        except SeafileAPIError as exc:
            first = first or exc
    if first is not None:
        raise first


class _FileOpsMixin(ClientHost):
    """Operations on files and libraries: rename, copy, move, delete, zip downloads, history limits."""

    def rename_entry(self, repo_id: str, path: str, new_name: str) -> None:
        """Rename a file or directory in place (same parent); raises when refused.  A name already
        taken is NOT refused: the server answers success and stores ``name (1)``."""
        status = self.rename_entry_result(repo_id, path, new_name)[0]
        if status not in (200, 201):
            raise SeafileAPIError(f"the server refused to rename {path} to {new_name}: HTTP {status}", http_status=status)

    def rename_entry_result(self, repo_id: str, path: str, new_name: str) -> "tuple[int, str | None]":
        """Rename, and say what the server answered: ``(status, landing name)``.

        The landing name is where the bytes now are: *new_name*, or ``new_name (1)`` when that name was
        taken (measured on CE 13.0.29: the reply is a download URL whose last segment, percent-encoded, is
        the name).  ``None`` when the reply names nothing parseable, which a caller treats as a failure of
        the object, never as the name being free (RESUME.md D1 step 4, round 4).
        """
        clean_path = "/" + path.strip("/")
        url = f"{self.server_url}/api2/repos/{repo_id}/file/?p={quote(clean_path, safe='/')}"
        # A 429 is waited out, as a DELETE's is: the rename that publishes a payload or LFS object
        # answered a bare False for it, and the caller read that as "a name already taken"
        # (review 134c8af, fable-E2).
        # Not followed: Seafile answers a rename with ``301`` whose ``Location`` names the landing (measured on CE 13.0.29, review
        # R7 Opus P4 and Gemini).  Following it made a second request, minted a download token, and behind a proxy that
        # emits an ``http://`` Location dropped the Authorization header and answered 401 *after the rename had succeeded*.
        resp = self._send_waiting_out_a_throttle(lambda: self.session.post(
            url, data={"operation": "rename", "newname": new_name}, timeout=self.timeout, allow_redirects=False
        ))
        if resp.status_code in (301, 302):
            try:
                # ``unquote``, not ``parse_qs``: a literal ``+`` in a file name is not a space (review R8 Gemini P10), and the
                # landing is a *name*: an empty one, ``.``, ``..`` or one holding a slash is refused, because a caller deletes by it
                # (DeepSeek P2: ``p=/blobs/ab/..`` would have named the folder above).
                query = urlparse(resp.headers.get("Location", "")).query
                where = unquote(next((part[2:] for part in query.split("&") if part.startswith("p=")), ""))
                leaf = where.rstrip("/").rpartition("/")[2]
                folder = "/".join(x for x in where.rstrip("/").rpartition("/")[0].split("/") if x)
                asked = "/".join(x for x in clean_path.rstrip("/").rpartition("/")[0].split("/") if x)
                # a rename keeps the folder: a landing in another one is not an answer to this rename
                if leaf in ("", ".", "..") or "/" in leaf or "\\" in leaf or folder != asked:
                    leaf = ""
            except Exception:
                leaf = ""
            # The redirect **is** the success answer.  One that names no landing still renamed: "applied, landing unknown", never "refused" (a caller's way out of a refusal deletes).
            return 200, (leaf or None)
        if resp.status_code not in (200, 201):
            return resp.status_code, None
        try:
            said = resp.text.strip().strip('"')
            leaf = unquote(urlparse(said).path.rpartition("/")[2]) if said.startswith(("http://", "https://")) else ""
            if leaf in (".", "..") or "/" in leaf or "\\" in leaf:
                leaf = ""
        except Exception:
            leaf = ""
        return resp.status_code, (leaf or None)

    def rename_dir(self, repo_id: str, path: str, new_name: str) -> None:
        """Rename a folder in place (same parent), through the folder endpoint; raises when the server refuses.

        A name already taken must be avoided by the caller: the server answers 200 and stores ``name (1)`` (PROTOCOL F38), and a move of a folder does the same (F39).
        """
        clean_path = "/" + path.strip("/")
        url = f"{self.server_url}/api2/repos/{repo_id}/dir/?p={quote(clean_path, safe='/')}"
        resp = self._send_waiting_out_a_throttle(lambda: self.session.post(
            url, data={"operation": "rename", "newname": new_name}, timeout=self.timeout, allow_redirects=False))
        if resp.status_code not in (200, 201):
            raise SeafileAPIError(f"the server refused to rename the folder {clean_path} to {new_name}: HTTP {resp.status_code} {self._said(resp.text)}", http_status=resp.status_code)
        self._forget_dirs_under(repo_id, clean_path)

    def uploaded_bytes(self, repo_id: str, parent_dir: str, file_name: str) -> "int | None":
        """Bytes the server holds of a chunked upload in progress under *file_name*; ``None`` when unanswered.

        Measured on CE 13.0.29: the count while the upload is in progress, **0 once it is complete**, and
        0 for a name that never existed -- so 0 is never proof that nothing is stored (RESUME.md section 1).
        A failed or malformed answer is ``None``, never 0: "unknown" and "nothing" lead to different actions.
        """
        url = f"{self.server_url}/api/v2.1/repos/{repo_id}/file-uploaded-bytes/"
        try:
            resp = self.session.get(
                url, params={"parent_dir": "/" + parent_dir.strip("/"), "file_name": file_name}, timeout=self.timeout
            )
            if resp.status_code != 200:
                return None
            held = resp.json().get("uploadedBytes")
        except (requests.RequestException, ValueError, AttributeError):
            return None
        return held if isinstance(held, int) and not isinstance(held, bool) and held >= 0 else None

    def copy_entries(self, repo_id: str, src_parent: str, names: list[str], dst_parent: str) -> None:
        """Copy files or directories server-side, within one library.

        Moves metadata, not bytes: the copies share the originals' blocks (measured
        on CE 13.0: 20-30 ms for a 1,500-entry tree, 0 bytes added).  The
        destination directory must already exist and keeps the source names.  Raises when refused.
        """
        if len(names) > _ENTRIES_A_REQUEST:          # here, so that no caller can forget
            # every batch is tried: a caller that lists afterwards counts what did arrive
            _every_batch(lambda part: self.copy_entries(repo_id, src_parent, part, dst_parent), list(names))
            return
        url = f"{self.server_url}/api/v2.1/repos/sync-batch-copy-item/"
        body = {
            "src_repo_id": repo_id,
            "src_parent_dir": "/" + src_parent.strip("/"),
            "src_dirents": list(names),
            "dst_repo_id": repo_id,
            "dst_parent_dir": "/" + dst_parent.strip("/"),
        }
        resp = self._send_waiting_out_a_throttle(
            lambda: self.session.post(url, json=body, timeout=self.timeout)
        )
        if resp.status_code != 200:
            raise SeafileAPIError(f"the server refused to copy {len(names)} item(s) from {src_parent} to {dst_parent}: HTTP {resp.status_code} {self._said(resp.text)}", http_status=resp.status_code)

    def upload_parts(self, repo_id: str, parent_dir: str, parts: "list[tuple[str, bytes]]") -> int:
        """Several small files into one folder in **one POST** (several ``file`` parts; one library commit whatever the number: PROTOCOL F36), ``replace=0``: a taken name is stored numbered.
        The folder must exist (a missing one answers 400).  Returns the HTTP status; the caller lists the folder to learn what is there."""
        clean_parent = ("/" + parent_dir.strip("/")).rstrip("/") or "/"
        # the same folder takes several POSTs: one link serves them (as ``_upload``'s own cache; asked again after any refusal)
        links: "dict[tuple[str, str], tuple[str, float]]" = self.__dict__.setdefault("_upload_links", {})
        key = (repo_id, clean_parent)
        held = links.get(key) if self.reuse_upload_links else None
        if held is not None and time.monotonic() - held[1] < _client().UPLOAD_LINK_MAX_AGE:
            url = held[0]
        else:
            link_url = f"{self.server_url}/api2/repos/{repo_id}/upload-link/?p={quote(clean_parent, safe='/')}"
            resp = self.session.get(link_url, timeout=self.timeout)
            if resp.status_code != 200:
                raise SeafileAPIError(f"Failed to get upload link for {clean_parent}: HTTP {resp.status_code} {self._said(resp.text)}" + _denied_hint(resp, "write"), http_status=resp.status_code)
            url = self._adjust_url(resp.text.strip().strip('"'))
            if self.reuse_upload_links:
                links[key] = (url, time.monotonic())
        timeout = self._upload_timeout(None)
        content_type, body = _client()._multipart_parts({"parent_dir": clean_parent, "replace": "0"}, parts)
        posted = self._send_waiting_out_a_throttle(lambda: self._xfer("post", url, data=body, headers={"Content-Type": content_type}, timeout=timeout))
        if posted.status_code != 200:
            links.pop(key, None)
        return posted.status_code

    def move_entries(self, repo_id: str, src_parent: str, names: "list[str]", dst_parent: str) -> None:
        """Move named files of one folder into another folder of the same library in one commit (``sync-batch-move-item``; F9, F36).  A taken destination name is numbered, and a 200 does not say
        that anything moved: the caller proves by listing.  Raises when refused."""
        if len(names) > _ENTRIES_A_REQUEST:          # here, so that no caller can forget
            # every batch is tried: a caller that lists afterwards counts what did arrive
            _every_batch(lambda part: self.move_entries(repo_id, src_parent, part, dst_parent), list(names))
            return
        url = f"{self.server_url}/api/v2.1/repos/sync-batch-move-item/"
        body = {"src_repo_id": repo_id, "src_parent_dir": "/" + src_parent.strip("/"), "src_dirents": list(names), "dst_repo_id": repo_id, "dst_parent_dir": "/" + dst_parent.strip("/")}
        resp = self._send_waiting_out_a_throttle(lambda: self.session.post(url, json=body, timeout=self.timeout))
        if resp.status_code != 200:
            raise SeafileAPIError(f"the server refused to move {len(names)} item(s) from {src_parent} to {dst_parent}: HTTP {resp.status_code} {self._said(resp.text)}", http_status=resp.status_code)

    def _delete_waiting_out_a_throttle(self, url: str) -> requests.Response:
        """One DELETE, again after a 429 (at most three times, each wait capped).

        The session never re-sends a DELETE: after a timeout it may have landed.  A 429 is the
        rate limiter refusing the request before it acted, so waiting ``Retry-After`` and
        sending it again is safe, and it is the difference between ``--payload-delete`` ending
        as "the server refused to delete" after the history fetch and going on (review 9fe723f,
        fable-E1; AA23's last pool).
        """
        return self._send_waiting_out_a_throttle(lambda: self.session.delete(url, timeout=self.timeout))

    @staticmethod
    def _retry_after_seconds(resp: requests.Response) -> float:
        """What a 429 asks us to wait, in seconds: the header, else one second (``nan`` and text are not a time)."""
        try:
            wait = float(resp.headers.get("Retry-After", ""))
        except ValueError:
            return 1.0
        return 1.0 if wait != wait else wait

    def _send_waiting_out_a_throttle(self, send: Callable[[], requests.Response]) -> requests.Response:
        """*send*, again after a 429 (at most three times, each wait capped).

        For a request the session does not re-send on its own (a DELETE or a POST: after a
        timeout it may have landed).  A 429 refuses before acting, so the wait is safe.
        """
        _client()._wait_cooldown()          # the wait any request of this process was told to make holds for this one too
        resp = send()
        for _ in range(3):
            if resp.status_code != 429:
                break
            wait = self._retry_after_seconds(resp)
            _client()._start_cooldown(wait)
            still.pause(min(max(wait, 0.0), _client().RETRY_AFTER_CAP_SECONDS), still.SLOW_DOWN)
            resp = send()
        return resp

    def _not_done(self, what: str, resp: requests.Response) -> SeafileAPIError:
        """The error of a request the server did not carry out, with its status: a caller decides by the number, never by the words."""
        return SeafileAPIError(f"could not {what}: HTTP {resp.status_code} {self._said(resp.text)}" + _denied_hint(resp, "write"), http_status=resp.status_code)

    def delete_entry(self, repo_id: str, path: str) -> None:
        """Delete file or directory at path; raises when the server did not.  A name that is not there is answered 200."""
        clean_path = "/" + path.strip("/")
        # Seafile's /file/ endpoint deletes both files and directories,
        # while /dir/ returns 404 when deleting a file. Try /file/ first.
        url = f"{self.server_url}/api2/repos/{repo_id}/file/?p={quote(clean_path, safe='/')}"
        resp = self._delete_waiting_out_a_throttle(url)
        if resp.status_code == 200:
            self._forget_dirs_under(repo_id, clean_path)
            return
        dir_url = f"{self.server_url}/api2/repos/{repo_id}/dir/?p={quote(clean_path, safe='/')}"
        resp_dir = self._delete_waiting_out_a_throttle(dir_url)
        if resp_dir.status_code == 200:
            self._forget_dirs_under(repo_id, clean_path)
            return
        # "no folder of that name" is not why the file stayed: the first answer is, then
        raise self._not_done(f"delete {clean_path}", resp if resp_dir.status_code == 404 and resp.status_code != 404 else resp_dir)

    def delete_empty_folder(self, repo_id: str, path: str) -> "bool | None":
        """Delete the folder *path* when the server's id for it says that it holds nothing (tests/server_contract.py): ``False`` when it stays, ``None`` when
        its parent does not list it, which one wrong answer does too.  An empty listing alone may be a wrong answer,
        and the delete takes what is in the folder (W754, W758).  A file put there between this look and the delete goes to the library's trash."""
        clean_path = "/" + path.strip("/")
        parent, _, leaf = clean_path.rpartition("/")
        entry = next((e for e in self.list_dir(repo_id, parent or "/", fresh=True) if e.get("name") == leaf), None)
        if entry is None:
            return None
        if entry.get("type") != "dir" or entry.get("id") != "0" * 40:
            return False
        self.delete_entry(repo_id, clean_path)
        return True

    def remove_leftover(self, repo_id: str, path: str, *, file_only: bool = False) -> bool:
        """Delete a leftover of this program's own, which nothing depends on: never raises.  ``False`` when it stays, which is said once a process."""
        global _LEFTOVER_SAID
        try:
            if file_only:
                self.delete_file_checked(repo_id, path)
            else:
                self.delete_entry(repo_id, path)
        except (SeafileAPIError, requests.RequestException, OSError) as exc:
            if not _LEFTOVER_SAID:
                _LEFTOVER_SAID = True
                sys.stderr.write(f"Note: a leftover file on the server could not be removed and stays: {path} ({exc}). It takes space until a later cleanup takes it\n")
                sys.stderr.flush()
            return False
        return True

    def delete_file_checked(self, repo_id: str, path: str) -> None:
        """Delete a **file**: done when nothing is there, ``NotAFileError`` when a folder holds the name, ``SeafileAPIError`` when the server did not.

        ``delete_entry`` answers 200 for a missing name and, through ``/file/``, removes a whole folder tree (PROTOCOL.md F5, measured),
        so a delete that must never take a folder looks first (a fresh listing of the parent).  The look and the delete are two requests:
        the callers of this one delete names they made themselves (``<sha>.gc-<run>``), which nobody makes into a folder in between
        (typed delete, PLAN_0.12 C2a; round 9)."""
        clean_path = "/" + path.strip("/")
        parent, _, leaf = clean_path.rpartition("/")
        entries = self.list_dir(repo_id, parent or "/", fresh=True)
        entry = next((e for e in entries if e.get("name") == leaf), None)
        if entry is None:
            return
        if entry.get("type") == "dir":
            raise NotAFileError(f"{clean_path} is a folder, not a file: it is left alone")
        self.delete_entry(repo_id, clean_path)

    def batch_delete_files(self, repo_id: str, parent_dir: str, names: "list[str]") -> None:
        """Delete many named **files** of one folder in **one request** (``DELETE /api/v2.1/repos/batch-delete-item/``; one library commit for all of them; measured on CE 13.0.29: 60 files in
        0.08 s against 2.6 s one by one, and the server's trash lists each under its own name).  A name that is not there is ignored and the answer is still 200, and a folder of that name
        would go with its tree: the caller names only files it saw listed and lists the folder again to see which went (round 28).  Raises when the server did not answer 200."""
        url = f"{self.server_url}/api/v2.1/repos/batch-delete-item/"
        body = {"repo_id": repo_id, "parent_dir": "/" + parent_dir.strip("/"), "dirents": list(names)}
        resp = self._send_waiting_out_a_throttle(lambda: self.session.delete(url, json=body, timeout=self.timeout))
        if resp.status_code != 200:
            raise self._not_done(f"delete {len(names)} file(s) of {parent_dir}", resp)

    # ---- zip tasks (PROTOCOL F30, F32): many small files of one folder in one transfer ------------------------------------------------------
    def zip_task(self, repo_id: str, parent_dir: str, names: "list[str]") -> "tuple[str, str]":
        """Ask for a zip of the named files of one folder.  Returns ``("ok", token)``, or ``(kind, detail)`` with *kind* one of ``"missing"`` (404: every name, or a single name read as a folder),
        ``"failed"`` (500: a name is missing, or the task could not be made: split), ``"long"`` (414: the request line is too long), ``"throttled"`` (429, after the wait), ``"denied"`` (403: Pro
        refuses it) or ``"error"``.  Names go through ``quote(safe="")``; the session does not retry a 500 here (``_PatientAdapter.ONE_TRY_PATHS``)."""
        query = "parent_dir=" + quote("/" + parent_dir.strip("/"), safe="/") + "".join("&dirents=" + quote(n, safe="") for n in names)
        url = f"{self.server_url}/api/v2.1/repos/{repo_id}/zip-task/?{query}"
        resp = self.session.get(url, timeout=self.timeout)          # the session's adapter already waits a 429 out
        code = resp.status_code
        if code == 200:
            try:
                token = resp.json().get("zip_token")
            except (ValueError, AttributeError):
                token = None
            return ("ok", token) if isinstance(token, str) and token else ("error", "no token in the answer")
        kind = {404: "missing", 500: "failed", 414: "long", 429: "throttled", 403: "denied"}.get(code, "error")
        return kind, f"HTTP {code} {self._said(self._body_sample(resp))}"

    def zip_progress(self, token: str) -> "dict[str, Any]":
        """One poll of a zip task: ``{"zipped", "total", "failed", "failed_reason"}`` (an empty dict when the answer is not that).  A nonce and ``no-cache`` keep a proxy from replaying one answer
        for ever (F16)."""
        url = f"{self.server_url}/api/v2.1/query-zip-progress/?token={quote(token, safe='')}&_={time.monotonic_ns()}"
        resp = self.session.get(url, timeout=self.timeout, headers={"Cache-Control": "no-cache"})
        if resp.status_code == 404:
            return {"gone": True}
        if resp.status_code != 200:
            return {"error": resp.status_code}
        try:
            body = resp.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def zip_download(self, token: str, out: "Any", max_bytes: int, sample: "tuple[str, str] | None" = None) -> str:
        """Stream the finished zip into the open binary file *out*, at most *max_bytes*.  Returns ``"ok"``, ``"gone"`` (404), ``"big"`` (over the cap), ``"failed"`` (500), ``"throttled"`` (429) or ``"error"``; a link goes through the
        same host rules as every transfer link."""
        if self._file_root is None and sample is not None:
            with self._file_root_lock:
                if self._file_root is None and not self._file_root_asked:
                    # a zip link is not handed out: its host is the file server's, which a download link names (a split-host or sub-path server answers nothing at ``<server>/seafhttp``)
                    resp0 = self.session.get(f"{self.server_url}/api2/repos/{sample[0]}/file/?p={quote(sample[1], safe='/')}", timeout=self.timeout)
                    if resp0.status_code == 200:                  # only an answer counts as asked: a file that is gone teaches nothing, the next one may
                        self._file_root_asked = True              # (a link of another shape teaches nothing, however often it is read)
                        self._adjust_url(resp0.text.strip().strip('"'))
        root = self._file_root or f"{self.server_url}/seafhttp"
        url = self._reachable_url(f"{root}/zip/{quote(token, safe='')}")
        resp = self._xfer("get", url, timeout=self.timeout, stream=True, headers=_client()._IDENTITY_ENCODING)
        try:
            if resp.status_code == 404:
                return "gone"
            if resp.status_code == 429:
                return "throttled"
            if resp.status_code == 500:                  # the task failed (PROTOCOL F32)
                return "failed"
            if resp.status_code != 200:
                return "error"
            total = 0
            for chunk in self._stream_chunks(resp, url, 1 << 16):          # a body that broke off is a connection error here as everywhere (round 34, Gemini D9)
                total += len(chunk)
                if total > max_bytes:
                    return "big"
                out.write(chunk)
            return "ok"
        finally:
            resp.close()

    def refuse_writes(self, refuse: bool) -> None:
        """Send nothing that writes (``--dry-run``), or send as usual again."""
        self.session.writes_refused = refuse                     # type: ignore[attr-defined]

    def create_library(self, name: str) -> str:
        """Create an unencrypted library called *name* and return its id."""
        resp = self.session.post(
            f"{self.server_url}/api2/repos/", data={"name": name}, timeout=self.timeout
        )
        if resp.status_code not in (200, 201):
            raise SeafileAPIError(
                f"Failed to create library '{name}': HTTP {resp.status_code} {self._said(resp.text)}",
                http_status=resp.status_code,
            )
        try:
            body = resp.json()
        except ValueError:
            body = None
        rid = (body.get("repo_id") or body.get("id")) if isinstance(body, dict) else None
        if not isinstance(rid, str) or not rid:
            raise SeafileAPIError(
                f"The server created '{name}' but did not return its id; check the Seafile web UI"
            )
        self._repos_cache[name] = rid
        return rid

    def get_history_limit(self, repo_id: str) -> int | None:
        """How many days of history the library keeps (-1 all, 0 none), or None if unreadable."""
        try:
            return self._read_history_limit(repo_id)
        except requests.RequestException:
            return None

    def _read_history_limit(self, repo_id: str) -> int | None:
        """:meth:`get_history_limit`, but a lost connection raises."""
        resp = self.session.get(f"{self.server_url}/api2/repos/{repo_id}/history-limit/", timeout=self.timeout)
        try:
            days = resp.json().get("keep_days") if resp.status_code == 200 else None
        except (ValueError, AttributeError):
            return None
        return days if isinstance(days, int) and not isinstance(days, bool) else None

    def set_history_limit(self, repo_id: str, days: int) -> None:
        """Keep *days* days of history (-1 all, 0 none); raises when the server did not accept it, or does not show it afterwards."""
        resp = self.session.put(          # a dropped connection raises SeafileConnectionError itself: "run it again" hangs on that type
            f"{self.server_url}/api2/repos/{repo_id}/history-limit/",
            data={"keep_days": str(days)},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise SeafileAPIError(f"the server did not accept a history of {days} days: HTTP {resp.status_code} {self._said(resp.text)}", http_status=resp.status_code)
        kept = self._read_history_limit(repo_id)
        if kept != days:
            raise SeafileAPIError(f"the server answered that it is done, but the setting {'cannot be read back' if kept is None else f'reads {kept}'}")

    def _forget_dirs_under(self, repo_id: str, path: str) -> None:
        """Drop the "this directory exists" memory for *path* and everything below it.

        ``mkdir_p`` trusts that memory; after a delete it would otherwise skip
        re-creating a directory the server no longer has (and the next copy or
        upload into it would be refused).
        """
        prefix = path.rstrip("/") + "/"
        self._known_dirs = {
            (rid, known) for rid, known in self._known_dirs
            if not (rid == repo_id and (known == path.rstrip("/") or known.startswith(prefix)))
        }
