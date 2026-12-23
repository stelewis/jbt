"""Project-wide advisory writer exclusion."""

from __future__ import annotations

import errno
import fcntl
import os
import platform
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.filesystem import open_root

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

_LOCK_NAME = ".writer.lock"


@dataclass
class WriterLock:
    """Token valid only during its writer_lock context."""

    root: Path
    directory_fd: int
    lock_fd: int
    pid: int
    active: bool = True


@contextmanager
def writer_lock(root: Path) -> Generator[WriterLock]:
    """Refuse competing project writers; caller owns transaction scope."""
    if platform.system() not in {"Darwin", "Linux"}:
        raise StorageError(StorageCode.PLATFORM)
    with open_root(root) as directory:
        try:
            lock_fd = os.open(
                _LOCK_NAME,
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=directory,
            )
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise StorageError(StorageCode.PATH) from error
            raise
        try:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                raise StorageError(StorageCode.PATH)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise StorageError(StorageCode.LOCKED) from error
            os.fsync(directory)
            token = WriterLock(root, directory, lock_fd, os.getpid())
            try:
                yield token
            finally:
                token.active = False
        finally:
            os.close(lock_fd)


def require_lock(root: Path, lock: WriterLock) -> int:
    """Return the locked root descriptor if this process still holds it."""
    if root != lock.root or not lock.active or lock.pid != os.getpid():
        raise StorageError(StorageCode.LOCK_REQUIRED)
    try:
        opened = os.fstat(lock.directory_fd)
        named = root.stat(follow_symlinks=False)
        held = os.fstat(lock.lock_fd)
        lock_name = os.stat(_LOCK_NAME, dir_fd=lock.directory_fd, follow_symlinks=False)
        if (opened.st_dev, opened.st_ino) != (
            named.st_dev,
            named.st_ino,
        ) or not stat.S_ISREG(held.st_mode):
            raise StorageError(StorageCode.LOCK_REQUIRED)
        if (held.st_dev, held.st_ino) != (lock_name.st_dev, lock_name.st_ino):
            raise StorageError(StorageCode.LOCK_REQUIRED)
    except OSError as error:
        raise StorageError(StorageCode.LOCK_REQUIRED) from error
    return lock.directory_fd
