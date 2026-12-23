"""Content-addressed retention of authored and derived input bytes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jbt.artifacts.integrity import (
    ArtifactIntegrityError,
    byte_digest,
    require_digest,
)
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.filesystem import directory, open_root, read, write_immutable
from jbt.storage.lock import require_lock

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.storage.lock import WriterLock


def put_retained(root: Path, payload: bytes, *, lock: WriterLock) -> str:
    """Retain authored snapshot bytes without inventing an acquisition."""
    root_fd = require_lock(root, lock)
    if not isinstance(payload, bytes):
        raise StorageError(StorageCode.PATH)
    digest = byte_digest(payload)
    with directory(root_fd, "inputs", create=True) as inputs:
        write_immutable(inputs, digest, payload)
    return digest


def read_retained(root: Path, digest: str) -> bytes:
    """Read a pinned authored input, verifying actual opened bytes."""
    try:
        require_digest(digest)
    except ArtifactIntegrityError as error:
        raise StorageError(StorageCode.PATH) from error
    with open_root(root) as root_fd:
        try:
            with directory(root_fd, "inputs") as inputs:
                payload = read(inputs, digest)
        except FileNotFoundError as error:
            raise StorageError(StorageCode.MISSING) from error
    if byte_digest(payload) != digest:
        raise StorageError(StorageCode.CORRUPT)
    return payload
