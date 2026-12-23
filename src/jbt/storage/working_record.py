"""Atomic installation of the editable working record."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.filesystem import replace_file, write_new
from jbt.storage.lock import require_lock

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.storage.lock import WriterLock

_NAME = "record.json"


def write_record(root: Path, payload: bytes, *, create: bool, lock: WriterLock) -> None:
    """Install the working record atomically under its project writer lock."""
    directory = require_lock(root, lock)
    if create:
        write_new(directory, _NAME, payload)
        return
    replace_file(directory, _NAME, payload, prefix="record")
    try:
        os.fsync(directory)
    except OSError as error:
        raise StorageError(StorageCode.UNCERTAIN, _NAME) from error
