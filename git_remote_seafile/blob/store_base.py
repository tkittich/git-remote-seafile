"""Shared exception types and failure helper for the ``sfblob`` object store (STORE.md)."""

from __future__ import annotations

from pathlib import Path

from ..client_base import SeafileConnectionError, status_of


class StoreError(Exception):
    """A store problem a person can act on (the message says what and what to do)."""

    #: what the server answered, when that is what failed: a caller decides by it, never by the words
    http_status: "int | None" = None


class SourceChanged(StoreError):
    """The bytes of a file are not those its hash was made of: it changed during the put, or before it in a way that leaves size and time (W818)."""

    def __init__(self, name: str, source: "Path | None") -> None:
        super().__init__(f"{name} changed while it was being put, or before it without a new time (a program that writes through a memory map does that); nothing was stored, run again")
        self.source = source


class NotInStore(StoreError):
    """No object of that name is in the store (as opposed to one that could not be read)."""


class StoreTransportError(StoreError):
    """The server or the network failed (a dropped connection, a timeout): the command may be run again.  ``sfblob`` exits 3
    for it, and 1 for a fact about the store (an object that is not there, a marker it will not use)."""


def store_failure(what: str, exc: Exception) -> StoreError:
    """Turn a client exception into :class:`StoreError` or :class:`StoreTransportError` with HTTP status."""
    failure = (StoreTransportError if isinstance(exc, SeafileConnectionError) else StoreError)(what)
    failure.http_status = status_of(exc)
    return failure


_failure = store_failure


class DestinationExists(StoreError):
    """``get`` found the destination taken (before the copy, or when the placing found it taken): never overwritten."""


class NotWritten(StoreError):
    """A write on this machine failed (a full disk, no rights): asking the server again cannot help, and there may be a part of the file under its name (W777)."""
