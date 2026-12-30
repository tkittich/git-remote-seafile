"""Typing only: what the parts of ``SeafileClient`` (the mixins in ``client_credentials``, ``client_dirs`` and ``client_files``) find on ``self``.

At run time ``ClientHost`` is an empty class; the type checker reads the declarations, so a part that uses an attribute or method of the
whole client is checked against the signature the whole client really has.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import threading
    from collections.abc import Iterator
    from typing import Any, Callable

    import requests

    class ClientHost:
        server_url: str
        timeout: int
        session: requests.Session
        layout_root: str | None
        store_layout: bool
        reuse_upload_links: bool
        _known_dirs: set[tuple[str, str]]
        _repos_cache: dict[str, str]
        _file_root: str | None
        _file_root_lock: threading.Lock
        _file_root_asked: bool
        token: str | None
        username: str | None
        _git_credential_username: str | None
        _token_source: str
        _git_credential_confirmed: bool
        _git_credential_note: str
        _config_wants_git: bool

        def _said(self, text: object, *secrets: str) -> str: ...
        def _ask_now(self, url: str) -> requests.Response: ...
        def _xfer(self, method: str, url: str, **kwargs: Any) -> requests.Response: ...
        def _adjust_url(self, raw_url: str) -> str: ...
        def _reachable_url(self, raw_url: str) -> str: ...
        def _upload_timeout(self, read_timeout: float | None = None) -> tuple[float, float]: ...
        def _stream_chunks(self, resp: requests.Response, url: str, chunk_size: int) -> Iterator[bytes]: ...
        def _json_body(self, resp: Any, what: str) -> Any: ...
        def _send_waiting_out_a_throttle(self, send: Callable[[], requests.Response]) -> requests.Response: ...
        @staticmethod
        def _retry_after_seconds(resp: requests.Response) -> float: ...
        def list_dir(self, repo_id: str, path: str = "/", *, fresh: bool = False) -> list[dict[str, Any]]: ...
        def list_dir_checked(self, repo_id: str, path: str = "/", *, fresh: bool = False) -> list[dict[str, Any]] | None: ...
        def delete_entry(self, repo_id: str, path: str) -> None: ...

        def delete_empty_folder(self, repo_id: str, path: str) -> bool | None: ...

        @staticmethod
        def _body_sample(resp: requests.Response) -> bytes: ...

else:

    class ClientHost:
        pass
